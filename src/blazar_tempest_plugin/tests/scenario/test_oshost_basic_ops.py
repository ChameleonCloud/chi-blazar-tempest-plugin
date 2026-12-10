import copy
import json
import time

from oslo_log import log as logging
from tempest import config
from tempest.common import waiters as tempest_waiters
from tempest.lib import decorators
from tempest.lib.common.utils import test_utils
from testtools import matchers

from blazar_tempest_plugin.common import exceptions, waiters
from blazar_tempest_plugin.tests.scenario.base import ReservationScenarioTest

CONF = config.CONF
LOG = logging.getLogger(__name__)


def pp(data):
    print(json.dumps(data, indent=2))


class TestReservableBaremetalNode(ReservationScenarioTest):
    """Basic existence test, we will test the following

    1. make a reservation for any one baremetal host
    2. wait for it to start
    3. create an instance using the reservation
    4. ensure we can ssh to it using a floating ip
    5. delete the lease, and check that Blazar deleted the instance

    Where floating IP reservations are enabled, the lease also reserves a
    floating IP, the instance uses it for ssh, and step 5 checks that Blazar
    deleted it too.

    Much of the logic is copied from tempest.scenario.test_server_basic_ops
    """

    @classmethod
    def skip_checks(cls):
        super().skip_checks()
        if not CONF.reservation_feature_enabled.host_plugin:
            raise cls.skipException("host reservations are not enabled")

    @decorators.attr(type="smoke")
    @decorators.attr(type="slow")
    def test_reservable_server_basic_ops(self):
        reserve_fip = CONF.reservation_feature_enabled.floatingip_plugin
        extra_reservations = []
        if reserve_fip:
            extra_reservations.append(self._floatingip_reservation_request())

        lease = self._reserve_physical_host(extra_reservations=extra_reservations)

        reserved_hosts = self._get_reserved_hosts(lease)
        LOG.info(f"got reserved_hosts {reserved_hosts}")

        reservation_id = self._get_host_reservation(lease)
        LOG.info(f"got reservation id {reservation_id}")

        server_kwargs = dict(
            scheduler_hints={"reservation": reservation_id},
            flavor=CONF.reservation.reservable_flavor_ref,
        )
        fip = None
        if reserve_fip:
            fip = self._get_reserved_floatingip(lease)
            self.instance = self._create_server_with_floating_ip(fip, **server_kwargs)
        else:
            keypair = self.create_keypair()
            self.instance = self.create_server(
                keypair=keypair, wait_until="SSHABLE", **server_kwargs
            )

        # Delete the lease here rather than leave it to cleanup, which would
        # delete the server first and so never test Blazar's cleanup.
        self._delete_lease_and_wait(lease["id"])
        self._assert_deleted(
            f"server {self.instance['id']}",
            self.servers_client.show_server,
            self.instance["id"],
        )
        if fip:
            self._assert_floatingip_deleted(fip)


class TestReservableBaremetalNodeNegative(ReservationScenarioTest):
    credentials = ["primary", "alt"]

    # Only the prefix is stable. What follows varies by site and release, e.g.
    # "There are not enough hosts available. ..." or "Scheduling failed: ..."
    NO_VALID_HOST_PREFIX = "No valid host was found."

    @classmethod
    def skip_checks(cls):
        super().skip_checks()
        if not CONF.reservation_feature_enabled.host_plugin:
            raise cls.skipException("host reservations are not enabled")

    @classmethod
    def setup_clients(cls):
        super().setup_clients()
        cls.alt_leases_client = cls.os_alt.reservation.LeasesClient()

    def _launch_instance_with_reservation(
        self,
        reservation_id=None,
        **kwargs,
    ):
        launch_kwargs = copy.deepcopy(kwargs)
        launch_kwargs.setdefault("flavor", CONF.reservation.reservable_flavor_ref)
        if reservation_id:
            launch_kwargs["scheduler_hints"] = {"reservation": reservation_id}

        instance = self.create_server(**launch_kwargs)
        return instance

    @decorators.attr(type="smoke")
    @decorators.attr(type="negative")
    def test_server_no_hint(self):
        """If configured, ensure instances cannot be launched without a reservation."""

        # self.assertRaises(
        #     exceptions.BuildErrorException,
        #     self._launch_instance_with_reservation,
        #     reservation_id=None,
        # )

        # should succeed, but server will move to error state
        server = self._launch_instance_with_reservation(
            validatable=False, wait_until=False
        )

        # wait for the server to either schedule, or move to an error state
        server_wait = waiters._wait_for_server_scheduling(
            self.servers_client, server["id"]
        )
        self.assertIn("status", server_wait)
        self.assertEqual("ERROR", server_wait["status"])
        self.assertIn("fault", server_wait)
        instance_fault = server_wait["fault"]

        # validate that nova returns the expected error code and message for this case
        # we'll need to update this if we improve/change the error messaging
        self.assertIn("code", instance_fault)
        self.assertEqual(500, instance_fault["code"])
        self.assertIn("message", instance_fault)
        self.assertThat(
            instance_fault["message"],
            matchers.StartsWith(self.NO_VALID_HOST_PREFIX),
        )

    @decorators.attr(type="smoke")
    @decorators.attr(type="negative")
    def test_server_invalid_reservation(self):
        """If configured, ensure instances cannot be launched without a reservation."""

        FAKE_RESERVATION_ID = "106bbc8d-f417-44fa-8483-00b51b574a2c"

        # self.assertRaises(
        #     exceptions.BuildErrorException,
        #     self._launch_instance_with_reservation,
        #     reservation_id=FAKE_RESERVATION_ID,
        # )
        server = self._launch_instance_with_reservation(
            validatable=False, wait_until=False, reservation_id=FAKE_RESERVATION_ID
        )

        # wait for the server to either schedule, or move to an error state
        server_wait = waiters._wait_for_server_scheduling(
            self.servers_client, server["id"]
        )
        self.assertIn("status", server_wait)
        self.assertEqual("ERROR", server_wait["status"])
        self.assertIn("fault", server_wait)
        instance_fault = server_wait["fault"]

        # validate that nova returns the expected error code and message for this case
        # we'll need to update this if we improve/change the error messaging
        self.assertIn("code", instance_fault)
        self.assertEqual(500, instance_fault["code"])
        self.assertIn("message", instance_fault)
        self.assertThat(
            instance_fault["message"],
            matchers.StartsWith(self.NO_VALID_HOST_PREFIX),
        )

    @decorators.attr(type="smoke")
    @decorators.attr(type="negative")
    def test_server_other_project_reservation(self):
        lease = self._reserve_physical_host(leases_client=self.alt_leases_client)
        reservation_id = self._get_host_reservation(lease)

        # should fail, launching server from project #1, on lease from project #2
        # self.assertRaises(
        #     exceptions.BuildErrorException,
        #     self._launch_instance_with_reservation,
        #     reservation_id=reservation_id,
        # )

        server = self._launch_instance_with_reservation(
            validatable=False, wait_until=False, reservation_id=reservation_id
        )

        # wait for the server to either schedule, or move to an error state
        server_wait = waiters._wait_for_server_scheduling(
            self.servers_client, server["id"]
        )
        self.assertIn("status", server_wait)
        self.assertEqual("ERROR", server_wait["status"])
        self.assertIn("fault", server_wait)
        instance_fault = server_wait["fault"]

        # validate that nova returns the expected error code and message for this case
        # we'll need to update this if we improve/change the error messaging
        self.assertIn("code", instance_fault)
        self.assertEqual(500, instance_fault["code"])
        self.assertIn("message", instance_fault)
        self.assertThat(
            instance_fault["message"],
            matchers.StartsWith(self.NO_VALID_HOST_PREFIX),
        )

    @decorators.attr(type="smoke")
    @decorators.attr(type="negative")
    def test_two_servers_one_reserved(self):
        lease = self._reserve_physical_host()
        reservation_id = self._get_host_reservation(lease)

        # should succeed
        server1 = self._launch_instance_with_reservation(
            reservation_id=reservation_id,
            validatable=False,
            wait_until=False,
        )
	# we need to ignore errors on delete, since deleting
	# during "build" will move through error state
        self.addCleanup(
            tempest_waiters.wait_for_server_termination,
            self.servers_client,
            server1["id"],
            ignore_error=True,
        )
        self.addCleanup(
            test_utils.call_and_ignore_notfound_exc,
            self.servers_client.delete_server,
            server1["id"],
        )

        # should succeed, since we have a reservation
        spawning_server = waiters._wait_for_server_scheduling(
            self.servers_client, server1["id"]
        )
        self.assertIn("status", spawning_server)

        # ensure the spawning server is in a state that consumes placement resoruces
        self.assertIn(spawning_server["status"], ["ACTIVE", "BUILD"])

        # should fail, since we've used the only host in the aggregate.
        # this will return a 202 from nova, because creation succeeds
        # BUT, the server will move to an error state.
        server2 = self._launch_instance_with_reservation(
            reservation_id=reservation_id,
            validatable=False,
            wait_until=False,
        )

        # using this instead of assertRaises so we can validate the fault message
        server2_wait = waiters._wait_for_server_scheduling(
            self.servers_client, server2["id"]
        )
        self.assertIn("status", server2_wait)
        self.assertEqual("ERROR", server2_wait["status"])

        self.assertIn("fault", server2_wait)
        instance_fault = server2_wait["fault"]

        # validate that nova returns the expected error code and message for this case
        # we'll need to update this if we improve/change the error messaging
        self.assertIn("code", instance_fault)
        self.assertEqual(500, instance_fault["code"])
        self.assertIn("message", instance_fault)
        self.assertThat(
            instance_fault["message"],
            matchers.StartsWith(self.NO_VALID_HOST_PREFIX),
        )
