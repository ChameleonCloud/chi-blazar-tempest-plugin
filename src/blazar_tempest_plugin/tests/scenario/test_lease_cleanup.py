"""Check that deleting a lease cleans up what it provisioned.

Each test creates a lease, provisions a resource with it, deletes the lease,
and then checks the resource is gone. Bare metal is covered by
TestReservableBaremetalNode.test_reservable_server_basic_ops.

The checks run right after the lease is gone, without waiting. Blazar
finishes its cleanup before it deletes the lease, so anything still there
was missed, and waiting longer could let another cleanup job remove it and
hide the failure.

These tests use only what a non-admin user can see. The lease DELETE runs
the same per-reservation cleanup as a lease reaching its end date, so the
end-date path is not tested separately.
"""

from oslo_log import log as logging
from tempest import config
from tempest.lib import decorators
from tempest.lib.common.utils import test_utils

from blazar_tempest_plugin.tests.scenario.base import (
    ReservableNetworkScenarioTest,
    ReservationScenarioTest,
)

CONF = config.CONF
LOG = logging.getLogger(__name__)


class TestFlavorInstanceLeaseCleanup(ReservationScenarioTest):
    """Deleting a flavor:instance lease deletes its server and flavor.

    Where floating IP reservations are enabled, the lease also reserves a
    floating IP, attached to the server, which must be deleted too.
    """

    @classmethod
    def skip_checks(cls):
        super().skip_checks()
        if not CONF.reservation_feature_enabled.flavor_instance_plugin:
            raise cls.skipException("flavor reservations are not enabled")
        if not CONF.reservation.reservable_vm_flavor:
            raise cls.skipException("reservation.reservable_vm_flavor is not set")

    @decorators.attr(type="smoke")
    def test_lease_delete_cleans_up_server_and_flavor(self):
        reserve_fip = CONF.reservation_feature_enabled.floatingip_plugin
        extra_reservations = []
        if reserve_fip:
            extra_reservations.append(self._floatingip_reservation_request())

        flavor_id = self._get_flavor_id(CONF.reservation.reservable_vm_flavor)
        lease = self._reserve_flavor_host(
            flavor_id=flavor_id, extra_reservations=extra_reservations
        )
        # Blazar names the reservation's flavor after the reservation ID
        reservation_id = self._get_flavor_reservation(lease)

        fip = None
        if reserve_fip:
            fip = self._get_reserved_floatingip(lease)
            # TestReservableFlavorInstance already checks SSH to a reserved VM
            server = self._create_server_with_floating_ip(
                fip, ssh=False, flavor=reservation_id
            )
        else:
            server = self.create_server(wait_until="ACTIVE", flavor=reservation_id)

        self._delete_lease_and_wait(lease["id"])

        self._assert_deleted(
            f"server {server['id']}", self.servers_client.show_server, server["id"]
        )
        # A non-admin 404 here can also mean Blazar only removed the project's
        # access to the flavor. Blazar does both, but this can't tell them apart.
        self._assert_deleted(
            f"reserved flavor {reservation_id}",
            self.flavors_client.show_flavor,
            reservation_id,
        )
        if fip:
            self._assert_floatingip_deleted(fip)


class TestNetworkLeaseCleanup(ReservableNetworkScenarioTest):
    """Deleting a network lease deletes its network, set up as users do.

    The docs tell users to add a subnet and a router to a reserved network.
    Blazar's cleanup detaches the router and deletes the subnet and network.
    It keeps the router itself (on purpose, see Blazar's network plugin), so
    the test deletes that.
    """

    @classmethod
    def skip_checks(cls):
        super().skip_checks()
        if not CONF.reservation_feature_enabled.network_plugin:
            raise cls.skipException("network reservations are not enabled")

    @decorators.attr(type="smoke")
    def test_lease_delete_cleans_up_network(self):
        network_name = self.get_resource_name("-network")
        lease = self.reserve_network(network_name=network_name)

        networks = self.wait_for_reservable_network(self.networks_client, network_name)
        self.assertEqual(
            1, len(networks), f"expected 1 network named {network_name}: {networks}"
        )
        network = networks[0]
        # Blazar deletes it with the lease. This catches the case where it
        # doesn't, and Blazar skips a network that is already gone.
        self.addCleanup(
            test_utils.call_and_ignore_notfound_exc,
            self.networks_client.delete_network,
            network["id"],
        )

        subnet = self.create_subnet_on_isolated_network(network)
        router = self.create_new_router_for_subnet(subnet)

        self._delete_lease_and_wait(lease["id"])

        self._assert_deleted(
            f"reserved network {network['id']}",
            self.networks_client.show_network,
            network["id"],
        )
        self._assert_deleted(
            f"subnet {subnet['id']} on the reserved network",
            self.subnets_client.show_subnet,
            subnet["id"],
        )
        interfaces = self.ports_client.list_ports(
            device_id=router["id"], device_owner="network:router_interface"
        )["ports"]
        self.assertEqual(
            [],
            interfaces,
            f"cleanup failed: router {router['id']} still has interfaces after "
            f"the lease was deleted",
        )


class TestFloatingIPLeaseCleanup(ReservationScenarioTest):
    """Deleting a floating IP lease deletes the floating IP.

    The attached case is covered by the bare metal and flavor instance tests,
    which put a reserved floating IP on their server.
    """

    @classmethod
    def skip_checks(cls):
        super().skip_checks()
        if not CONF.reservation_feature_enabled.floatingip_plugin:
            raise cls.skipException("floating IP reservations are not enabled")

    @decorators.attr(type="smoke")
    def test_lease_delete_cleans_up_floatingip(self):
        lease = self._create_active_lease([self._floatingip_reservation_request()])
        reservation_id = self._get_reservation_id(lease, "virtual:floatingip")
        fip = self._get_reserved_floatingip(lease)

        self._delete_lease_and_wait(lease["id"])

        self._assert_floatingip_deleted(fip)
        self.assertEqual(
            [],
            self._list_reserved_floatingips(reservation_id),
            f"cleanup failed: floating IPs tagged reservation:{reservation_id} "
            f"still exist after the lease was deleted",
        )
