from oslo_log import log as logging
from tempest import config
from tempest.lib import decorators

from blazar_tempest_plugin.tests.scenario.base import ReservationScenarioTest

CONF = config.CONF
LOG = logging.getLogger(__name__)


class TestReservableFlavorInstance(ReservationScenarioTest):
    """Basic existence test for flavor (VM) reservations.

    1. make a flavor:instance reservation for one VM of the configured flavor
    2. wait for the lease to start
    3. create an instance using the reserved flavor
    4. ensure we can ssh to it using a floating ip

    Blazar creates a private flavor for the reservation whose ID is the
    reservation ID, so the instance is launched with that flavor and no
    scheduler hint.
    """

    @classmethod
    def skip_checks(cls):
        super().skip_checks()
        if not CONF.reservation_feature_enabled.flavor_instance_plugin:
            raise cls.skipException("flavor reservations are not enabled")
        if not CONF.reservation.reservable_vm_flavor:
            raise cls.skipException("reservation.reservable_vm_flavor is not set")

    @decorators.attr(type="smoke")
    def test_reservable_flavor_server_basic_ops(self):
        flavor_id = self._get_flavor_id(CONF.reservation.reservable_vm_flavor)
        lease = self._reserve_flavor_host(flavor_id=flavor_id)

        reservation_id = self._get_flavor_reservation(lease)
        LOG.info(f"got reservation id {reservation_id}")

        keypair = self.create_keypair()
        self.instance = self.create_server(
            keypair=keypair,
            wait_until="SSHABLE",
            flavor=reservation_id,
        )
