import copy
import time

import urllib3
from oslo_log import log as logging
from tempest import config
from tempest.common import waiters as lib_waiters
from tempest.lib import exceptions as lib_exc
from tempest.lib.common import validation_resources as vr
from tempest.lib.common.utils import data_utils, test_utils
from tempest.scenario import manager

from blazar_tempest_plugin.common import utils, waiters

CONF = config.CONF
LOG = logging.getLogger(__name__)

# What a lease DELETE can raise while Blazar is still cleaning up. The DELETE
# is a synchronous RPC call from blazar-api to blazar-manager, and the
# physical:host and flavor:instance cleanups wait up to 10 minutes for servers
# to go away. A slow cleanup can outlast:
# - the RPC timeout: blazar-api returns a 500 and the manager carries on
# - haproxy or tempest's http_timeout: a 504, or a client-side timeout. Tempest
#   retries the DELETE then, and the retry can see 409 (in progress) or 404.
# Any of these errors are not fatal, so the lease should continue to be polled.
LEASE_DELETE_MAYBE_IN_PROGRESS = (
    lib_exc.ServerFault,
    lib_exc.UnexpectedResponseCode,
    lib_exc.InvalidHTTPResponseBody,
    lib_exc.Conflict,
    lib_exc.NotFound,
    urllib3.exceptions.HTTPError,
)


class ReservationScenarioTest(manager.ScenarioTest):
    """Base class for scenario tests focused on reservable resources."""

    credentials = ["primary"]

    @classmethod
    def skip_checks(cls):
        super().skip_checks()
        if CONF.reservation.reservation_required:
            if not CONF.service_available.blazar:
                raise cls.skipException("Blazar is disabled but reservation_required=True")
            if CONF.reservation.reservation_type not in ("bare_metal", "kvm"):
                raise cls.skipException(
                    f"Invalid reservation_type: {CONF.reservation.reservation_type}"
                )

    @classmethod
    def setup_credentials(cls):
        cls.set_network_resources()
        super().setup_credentials()

    @classmethod
    def setup_clients(cls):
        super().setup_clients()
        cls.leases_client = cls.os_primary.reservation.LeasesClient()
        cls.flavors_client = cls.os_primary.compute.FlavorsClient()

    def get_resource_name(self, prefix):
        return data_utils.rand_name(
            prefix=CONF.resource_name_prefix,
            name=self.__class__.__name__ + prefix,
        )

    def create_test_lease(self, leases_client=None, lease_name=None, **kwargs):
        """Create a test lease with sane defaults for name and dates.
        Lease will be in the far future to ensure no conflicts."""

        # allow passing alternate credentials
        if not leases_client:
            leases_client = self.leases_client

        if not lease_name:
            lease_name = data_utils.rand_name(
                prefix=CONF.resource_name_prefix,
                name=__name__ + "-lease",
            )

        kwargs.setdefault("name", lease_name)
        kwargs.setdefault("start_date", "2050-12-26 12:00")
        kwargs.setdefault("end_date", "2050-12-27 12:00")

        lease_body = leases_client.create_lease(**kwargs)
        lease = lease_body["lease"]

        self.addCleanup(waiters.wait_for_lease_termination, leases_client, lease["id"])

        self.addCleanup(
            test_utils.call_and_ignore_notfound_exc,
            leases_client.delete_lease,
            lease["id"],
        )
        return lease

    def _reserve_physical_host(
        self, leases_client=None, node_type=None, extra_reservations=None
    ):
        """Create a lease for a physical host and wait for it to become active.
        Returns the reservation to be used for scheduling.

        extra_reservations are added to the same lease, e.g. a floating IP.
        """

        # allow passing alternate credentials
        if not leases_client:
            leases_client = self.leases_client

        resource_properties = ""
        if node_type:
            resource_properties = f'[ "==", "$node_type", "{node_type}" ]'

        host_reservation_request = {
            "min": "1",
            "max": "1",
            "resource_type": "physical:host",
            "hypervisor_properties": "",
            "resource_properties": resource_properties,
        }

        end_date = utils.time_offset_to_blazar_string(hours=1)
        lease = self.create_test_lease(
            leases_client=leases_client,
            start_date="now",
            end_date=end_date,
            reservations=[host_reservation_request] + (extra_reservations or []),
        )

        active_lease = waiters.wait_for_lease_status(
            leases_client, lease["id"], "ACTIVE"
        )

        return active_lease

    def _get_host_reservation(self, lease):
        for res in lease["reservations"]:
            if res["resource_type"] == "physical:host":
                return res["id"]

    def _get_reserved_hosts(self, lease):
        leases_hosts_body = self.leases_client.show_hosts_in_lease(lease["id"])
        hosts = [h for h in leases_hosts_body.get("hosts", [])]
        return hosts

    def _reserve_flavor_host(
        self, leases_client=None, flavor_id=None, extra_reservations=None
    ):
        """Create a lease for a flavor (KVM) and wait for ACTIVE.

        extra_reservations are added to the same lease, e.g. a floating IP.
        """
        if not leases_client:
            leases_client = self.leases_client

        flavor_reservation_request = {
            "resource_type": "flavor:instance",
            "affinity": None,
            "amount": 1,
            "flavor_id": flavor_id,
        }

        end_date = utils.time_offset_to_blazar_string(hours=1)
        lease = self.create_test_lease(
            leases_client=leases_client,
            start_date="now",
            end_date=end_date,
            reservations=[flavor_reservation_request] + (extra_reservations or []),
        )

        active_lease = waiters.wait_for_lease_status(
            leases_client, lease["id"], "ACTIVE"
        )

        return active_lease

    def _get_flavor_reservation(self, lease):
        """Get the reservation ID for a flavor reservation from a lease."""
        for res in lease["reservations"]:
            if res["resource_type"] == "flavor:instance":
                return res["id"]

    def _get_flavor_id(self, flavor_name):
        """Get the ID of a flavor by name."""
        flavors = self.flavors_client.list_flavors()["flavors"]
        flavor_id = next(
            (f['id'] for f in flavors if f['name'] == flavor_name), None
        )
        if flavor_id is None:
            self.fail(f"flavor {flavor_name!r} not found")
        return flavor_id

    def _create_active_lease(self, reservations, leases_client=None):
        """Create a one-hour lease starting now and wait for it to be ACTIVE."""
        if not leases_client:
            leases_client = self.leases_client

        end_date = utils.time_offset_to_blazar_string(hours=1)
        lease = self.create_test_lease(
            leases_client=leases_client,
            start_date="now",
            end_date=end_date,
            reservations=reservations,
        )
        return waiters.wait_for_lease_status(leases_client, lease["id"], "ACTIVE")

    def _get_reservation_id(self, lease, resource_type):
        """ID of the lease's reservation of the given resource type."""
        for res in lease["reservations"]:
            if res["resource_type"] == resource_type:
                return res["id"]
        self.fail(f"lease {lease['id']} has no {resource_type} reservation")

    def _floatingip_reservation_request(self, amount=1):
        """A virtual:floatingip reservation on the public network."""
        return {
            "resource_type": "virtual:floatingip",
            "network_id": CONF.network.public_network_id,
            "amount": amount,
        }

    def _list_reserved_floatingips(self, reservation_id):
        """Floating IPs Blazar created for a virtual:floatingip reservation.

        Blazar tags each one reservation:<reservation_id>.
        """
        return self.floating_ips_client.list_floatingips(
            tags=f"reservation:{reservation_id}"
        )["floatingips"]

    def _get_reserved_floatingip(self, lease):
        """The one floating IP Blazar created for the lease when it started."""
        reservation_id = self._get_reservation_id(lease, "virtual:floatingip")
        fips = self._list_reserved_floatingips(reservation_id)
        self.assertEqual(
            1,
            len(fips),
            f"expected 1 floating IP tagged reservation:{reservation_id}, "
            f"found {fips}",
        )
        fip = fips[0]
        # Blazar deletes it with the lease. This catches the case where it
        # doesn't, and Blazar skips a floating IP that is already gone.
        self.addCleanup(
            test_utils.call_and_ignore_notfound_exc,
            self.floating_ips_client.delete_floatingip,
            fip["id"],
        )
        return fip

    def _create_server_with_floating_ip(self, floating_ip, ssh=True, **kwargs):
        """Boot a server with floating_ip attached to it.

        With ssh=True, also wait until the server accepts SSH, like
        create_server(wait_until="SSHABLE"). That wait normally attaches an
        ad-hoc floating IP of its own, and a port takes only one, so hand it
        this one instead.
        """
        if (
            ssh
            and CONF.validation.run_validation
            and CONF.validation.connect_method == "floating"
        ):
            params = self._validation_resources_params_from_conf()
            params["floating_ip"] = False
            fixture = self.useFixture(
                vr.ValidationResourcesFixture(self.os_primary, **params)
            )
            resources = copy.deepcopy(fixture.resources)
            # the shape tempest gives its own validation floating IP
            resources["floating_ip"] = dict(
                floating_ip, ip=floating_ip["floating_ip_address"]
            )
            return self.create_server(
                validatable=True,
                validation_resources=resources,
                wait_until="SSHABLE",
                **kwargs,
            )

        server = self.create_server(
            wait_until="SSHABLE" if ssh else "ACTIVE", **kwargs
        )
        ports = self.ports_client.list_ports(device_id=server["id"])["ports"]
        self.assertEqual(
            1, len(ports), f"expected 1 port on server {server['id']}: {ports}"
        )
        self.floating_ips_client.update_floatingip(
            floating_ip["id"], port_id=ports[0]["id"]
        )
        return server

    def _delete_lease_and_wait(self, lease_id, leases_client=None):
        """Delete a lease and wait until Blazar has cleaned up after it.

        Fails with "cleanup failed" if the lease goes to ERROR or is still
        there after [reservation] lease_end_timeout.
        """
        if not leases_client:
            leases_client = self.leases_client

        try:
            leases_client.delete_lease(lease_id)
        except LEASE_DELETE_MAYBE_IN_PROGRESS as exc:
            LOG.warning(
                "DELETE of lease %s raised %r. Polling the lease to see "
                "whether cleanup finished.",
                lease_id,
                exc,
            )

        try:
            waiters.wait_for_lease_deleted(leases_client, lease_id)
        except (lib_exc.DeleteErrorException, lib_exc.TimeoutException) as exc:
            self.fail(f"cleanup failed: lease {lease_id} was not deleted: {exc}")

    def _assert_deleted(self, what, show, *args, **kwargs):
        """Fail with "cleanup failed" unless show(*args, **kwargs) is a 404."""
        try:
            body = show(*args, **kwargs)
        except lib_exc.NotFound:
            return
        self.fail(
            f"cleanup failed: {what} still exists after its lease was "
            f"deleted: {dict(body)}"
        )

    def _assert_floatingip_deleted(self, fip):
        """The reserved floating IP is deleted, not just detached."""
        self._assert_deleted(
            f"reserved floating IP {fip['floating_ip_address']}",
            self.floating_ips_client.show_floatingip,
            fip["id"],
        )


class ReservableNetworkScenarioTest(
    ReservationScenarioTest, manager.NetworkScenarioTest
):
    def reserve_network(
        self, resource_properties="", network_properties="", network_name=None
    ):
        """Lease a network starting now and wait for the lease to be ACTIVE.

        Blazar creates the network at lease start, named network_name. The
        lease doesn't include the network's ID; look it up by name with
        wait_for_reservable_network.
        """
        if not network_name:
            network_name = self.get_resource_name("-network")

        network_reservation_request = {
            "resource_type": "network",
            "network_name": network_name,
            "network_properties": network_properties,
            "resource_properties": resource_properties,
        }
        return self._create_active_lease([network_reservation_request])

    def wait_for_reservable_network(self, network_client, network_name):
        """Wait for network lease to become active.

        Returns a list of networks that were reserved.
        """

        def is_active(network: dict):
            return network.get("status") == "ACTIVE"

        start_time = time.time()
        while time.time() - start_time <= network_client.build_timeout:
            networks = self.networks_client.list_networks(name=network_name)["networks"]
            if len(networks) > 0 and all(is_active(net) for net in networks):
                return networks
            time.sleep(network_client.build_interval)
        raise lib_exc.TimeoutException

    def create_subnet_on_isolated_network(self, network):
        """Re-implement create subnet helper,
        assumption that network has no other subnets.

        """

        client = self.subnets_client

        subnet_name = self.get_resource_name("-subnet")
        subnet = client.create_subnet(
            network_id=network["id"],
            ip_version=4,
            cidr="10.20.30.32/28",
            name=subnet_name,
        )["subnet"]

        self.addCleanup(
            test_utils.call_and_ignore_notfound_exc,
            client.delete_subnet,
            subnet["id"],
        )
        return subnet

    def create_new_router_for_subnet(self, subnet):
        client = self.routers_client

        public_network_id = CONF.network.public_network_id
        router_name = self.get_resource_name("-router")

        router = client.create_router(
            name=router_name,
            external_gateway_info={"network_id": public_network_id},
        )["router"]

        self.addCleanup(
            test_utils.call_and_ignore_notfound_exc,
            client.delete_router,
            router["id"],
        )

        client.add_router_interface(router["id"], subnet_id=subnet["id"])
        self.addCleanup(
            test_utils.call_and_ignore_notfound_exc,
            client.remove_router_interface,
            router["id"],
            subnet_id=subnet["id"],
        )
        return router

    def get_server_port_id_and_ip4(self, server, ip_addr=None, **kwargs):
        """Override parent class to avoid needing os_admin."""

        if ip_addr and not kwargs.get("fixed_ips"):
            kwargs["fixed_ips"] = "ip_address=%s" % ip_addr

        # A port can have more than one IP address in some cases.
        # If the network is dual-stack (IPv4 + IPv6), this port is associated
        # with 2 subnets

        def _is_active(port):
            return port["status"] == "ACTIVE"

        # Wait for all compute ports to be ACTIVE.
        # This will raise a TimeoutException if that does not happen.
        client = self.ports_client
        try:
            ports = lib_waiters.wait_for_server_ports_active(
                client=client, server_id=server["id"], is_active=_is_active, **kwargs
            )
        except lib_exc.TimeoutException:
            LOG.error(
                "Server ports failed transitioning to ACTIVE for server: %s", server
            )
            raise

        port_map = [
            (p["id"], fxip["ip_address"])
            for p in ports
            for fxip in p["fixed_ips"]
            if _is_active(p)
        ]
        inactive = [p for p in ports if p["status"] != "ACTIVE"]
        if inactive:
            # This should just be Ironic ports, see _is_active() above
            LOG.debug("Instance has ports that are not ACTIVE: %s", inactive)

        self.assertNotEmpty(port_map, "No IPv4 addresses found in: %s" % ports)
        self.assertEqual(
            len(port_map),
            1,
            "Found multiple IPv4 addresses: %s. "
            "Unable to determine which port to target." % port_map,
        )
        return port_map[0]
