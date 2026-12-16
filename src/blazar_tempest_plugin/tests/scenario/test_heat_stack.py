import math

from oslo_log import log as logging
from tempest import config
from tempest.lib import decorators
from tempest.lib.common.utils import test_utils

from blazar_tempest_plugin.common import waiters
from blazar_tempest_plugin.tests.scenario.base import ReservationScenarioTest

CONF = config.CONF
LOG = logging.getLogger(__name__)

# Single reserved server, nothing else.
SINGLE_SERVER_TEMPLATE = """
heat_template_version: 2021-04-16

description: Smoke test - one server on a Blazar host reservation

parameters:
  reservation_id:
    type: string
  key_name:
    type: string
  image:
    type: string
  flavor:
    type: string
  network:
    type: string

resources:
  server:
    type: OS::Nova::Server
    properties:
      image: { get_param: image }
      flavor: { get_param: flavor }
      key_name: { get_param: key_name }
      networks:
        - network: { get_param: network }
      scheduler_hints: { reservation: { get_param: reservation_id } }

outputs:
  server_id:
    value: { get_resource: server }
"""


class TestHeatStackBasicOps(ReservationScenarioTest):
    """Can a user launch a reserved bare metal instance through Heat?

    1. reserve one bare metal host and wait for the lease to start
    2. create a stack with a single OS::Nova::Server using that reservation
    3. wait for CREATE_COMPLETE
    4. check the server from the stack output is ACTIVE in Nova
    5. delete the stack (cleanup), then the lease
    """

    @classmethod
    def skip_checks(cls):
        super().skip_checks()
        if not CONF.service_available.heat:
            raise cls.skipException("heat is not available")
        if not CONF.reservation_feature_enabled.host_plugin:
            raise cls.skipException("host reservations are not enabled")

    @classmethod
    def setup_clients(cls):
        super().setup_clients()
        cls.stacks_client = cls.os_primary.orchestration.StacksClient()

    def _create_stack(self, template, parameters):
        stack_name = self.get_resource_name("-stack")
        # Let Heat's own timeout line up with ours so a stuck build fails in
        # Heat (with a reason) rather than only in the waiter.
        timeout_mins = math.ceil(self.stacks_client.build_timeout / 60)
        body = self.stacks_client.create_stack(
            stack_name, template, parameters=parameters, timeout_mins=timeout_mins
        )
        stack_id = body["stack"]["id"]
        LOG.info(f"created stack {stack_name} ({stack_id})")

        # Cleanups run LIFO: delete the stack, wait for it to go, and only
        # then do the lease cleanups registered earlier.
        self.addCleanup(
            waiters.wait_for_stack_deletion, self.stacks_client, stack_name, stack_id
        )
        self.addCleanup(
            test_utils.call_and_ignore_notfound_exc,
            self.stacks_client.delete_stack,
            stack_name,
            stack_id,
        )
        return stack_name, stack_id

    @decorators.attr(type="smoke")
    @decorators.attr(type="slow")
    def test_stack_single_reserved_server(self):
        lease = self._reserve_physical_host()
        reservation_id = self._get_host_reservation(lease)
        LOG.info(f"got reservation id {reservation_id}")

        keypair = self.create_keypair()

        parameters = {
            "reservation_id": reservation_id,
            "key_name": keypair["name"],
            "image": CONF.compute.image_ref,
            "flavor": CONF.reservation.reservable_flavor_ref
            or CONF.compute.flavor_ref,
            "network": CONF.compute.fixed_network_name,
        }
        stack_name, stack_id = self._create_stack(SINGLE_SERVER_TEMPLATE, parameters)

        stack = waiters.wait_for_stack_status(
            self.stacks_client, stack_name, stack_id, "CREATE_COMPLETE"
        )

        outputs = {o["output_key"]: o["output_value"] for o in stack["outputs"]}
        self.assertIn("server_id", outputs)
        server = self.servers_client.show_server(outputs["server_id"])["server"]
        self.assertEqual("ACTIVE", server["status"])
