import ipaddress

from manila_tempest_tests.common import waiters as share_waiters
from oslo_log import log as logging
from tempest import config
from tempest.lib import decorators
from tempest.lib import exceptions as lib_exc
from tempest.lib.common.utils import data_utils, test_utils

from blazar_tempest_plugin.common import exceptions, utils, waiters
from blazar_tempest_plugin.tests.scenario.base import (
    ReservableNetworkScenarioTest,
)

CONF = config.CONF
LOG = logging.getLogger(__name__)

SHARE_SIZE_GB = 1
MOUNT_PATH = "/mnt/smoke-share"
# https://chameleoncloud.readthedocs.io/en/latest/technical/shares/mounting.html
MOUNT_OPTIONS = "nfsvers=4.2,proto=tcp"
MOUNT_TIMEOUT = 180
MOUNT_INTERVAL = 10
ACCESS_RULE_TIMEOUT = 600
ACCESS_RULE_INTERVAL = 15


class TestReservableBaremetalNodeShare(ReservableNetworkScenarioTest):
    """Mount a Manila share on a bare metal node on a storage network.

    1. reserve one bare metal host and one storage network in one lease,
       and wait for the lease to start
    2. check Blazar gave the network a subnet connected to the NFS router,
       and add a public router so the instance can get a floating IP
    3. create an NFS share and wait until it is available and Blazar has
       given the storage subnet access to it
    4. boot an instance on the storage network, give it a floating IP,
       and ssh in
    5. mount the share
    6. check the mount shows up in the instance with the share's export
       path, then write a file, remount, and read it back
    """

    @classmethod
    def skip_checks(cls):
        super().skip_checks()
        if not CONF.service_available.manila:
            raise cls.skipException("Manila is not available")
        if not CONF.reservation_feature_enabled.host_plugin:
            raise cls.skipException("host reservations are not enabled")
        if not CONF.reservation_feature_enabled.network_storage_plugin:
            raise cls.skipException("storage network reservations are not enabled")

    @classmethod
    def setup_clients(cls):
        super().setup_clients()
        cls.shares_client = cls.os_primary.share_v2.SharesV2Client()

    def _reserve_host_and_storage_network(self, network_name):
        host_reservation_request = {
            "min": "1",
            "max": "1",
            "resource_type": "physical:host",
            "hypervisor_properties": "",
            "resource_properties": "",
        }
        network_reservation_request = {
            "resource_type": "network",
            "network_name": network_name,
            "network_properties": "",
            "resource_properties": '["==","$usage_type","storage"]',
        }
        lease = self.create_test_lease(
            start_date="now",
            end_date=utils.time_offset_to_blazar_string(hours=1),
            reservations=[
                host_reservation_request,
                network_reservation_request,
            ],
        )
        try:
            return waiters.wait_for_lease_status(
                self.leases_client, lease["id"], "ACTIVE"
            )
        except exceptions.LeaseErrorException:
            reservations = self.leases_client.show_lease(lease["id"])["lease"][
                "reservations"
            ]
            statuses = {r["resource_type"]: r["status"] for r in reservations}
            self.fail(
                f"lease {lease['id']} went to ERROR; reservation statuses: {statuses}"
            )

    def _get_storage_subnet(self, network_name):
        """Check Blazar set up the storage network, and return its subnet."""
        networks = self.wait_for_reservable_network(self.networks_client, network_name)
        self.assertEqual(1, len(networks), f"expected one network named {network_name}")
        network = networks[0]
        self.assertEqual(
            1, len(network["subnets"]), "expected one subnet on the storage network"
        )
        subnet = self.subnets_client.show_subnet(network["subnets"][0])["subnet"]
        router_ips = [
            fixed_ip["ip_address"]
            for port in self.ports_client.list_ports(
                network_id=network["id"],
                device_owner="network:router_interface",
            )["ports"]
            for fixed_ip in port["fixed_ips"]
        ]
        self.assertIn(
            subnet["gateway_ip"],
            router_ips,
            "the storage subnet isn't connected to the NFS router",
        )
        LOG.info(f"storage subnet {subnet['cidr']}, gateway {subnet['gateway_ip']}")
        return subnet

    def _add_public_router(self, subnet):
        """Connect the storage subnet to the public network."""
        router = self.routers_client.create_router(
            name=self.get_resource_name("-router"),
            external_gateway_info={"network_id": CONF.network.public_network_id},
        )["router"]
        self.addCleanup(
            test_utils.call_and_ignore_notfound_exc,
            self.routers_client.delete_router,
            router["id"],
        )
        port = self.ports_client.create_port(
            network_id=subnet["network_id"],
            fixed_ips=[{"subnet_id": subnet["id"]}],
            name=self.get_resource_name("-router-port"),
        )["port"]
        self.addCleanup(
            test_utils.call_and_ignore_notfound_exc,
            self.ports_client.delete_port,
            port["id"],
        )
        self.routers_client.add_router_interface(router["id"], port_id=port["id"])
        self.addCleanup(
            test_utils.call_and_ignore_notfound_exc,
            self.routers_client.remove_router_interface,
            router["id"],
            port_id=port["id"],
        )
        return router

    def _create_share(self):
        share = self.shares_client.create_share(
            share_protocol="NFS",
            size=SHARE_SIZE_GB,
            name=self.get_resource_name("-share"),
        )["share"]
        self.addCleanup(
            self.shares_client.wait_for_resource_deletion,
            share_id=share["id"],
        )
        self.addCleanup(
            test_utils.call_and_ignore_notfound_exc,
            self.shares_client.delete_share,
            share["id"],
        )
        share_waiters.wait_for_resource_status(
            self.shares_client, share["id"], "available"
        )
        return self.shares_client.get_share(share["id"])["share"]

    def _get_export_path(self, share_id):
        locations = self.shares_client.list_share_export_locations(share_id)[
            "export_locations"
        ]
        LOG.info(f"share {share_id} export locations: {locations}")
        self.assertNotEmpty(locations, "share has no export locations")
        preferred = [loc for loc in locations if loc.get("preferred")]
        return (preferred or locations)[0]["path"]

    def _wait_for_active_access_rule(self, share_id):
        """Wait for Blazar to give the storage subnet access to the share."""
        rules = []

        def _has_active_rule():
            rules[:] = self.shares_client.list_access_rules(share_id)["access_list"]
            return any(rule["state"] == "active" for rule in rules)

        if not test_utils.call_until_true(
            _has_active_rule, ACCESS_RULE_TIMEOUT, ACCESS_RULE_INTERVAL
        ):
            self.fail(
                f"share {share_id} never got an active access rule; rules: {rules}"
            )
        LOG.info(f"share {share_id} access rules: {rules}")
        return [rule for rule in rules if rule["state"] == "active"]

    def _assert_rule_covers(self, rules, fixed_ip):
        ip = ipaddress.ip_address(fixed_ip)
        for rule in rules:
            if rule["access_type"] != "ip":
                continue
            if ip in ipaddress.ip_network(rule["access_to"], strict=False):
                self.assertEqual("rw", rule["access_level"])
                return
        self.fail(f"no active access rule covers {fixed_ip}; rules: {rules}")

    def _ensure_nfs_client(self, ssh):
        found = ssh.exec_command("sudo sh -c 'command -v mount.nfs4 || true'").strip()
        if found:
            return
        LOG.info("mount.nfs4 not found in the image, installing nfs-common")
        ssh.exec_command(
            "sudo DEBIAN_FRONTEND=noninteractive apt-get -qq update && "
            "sudo DEBIAN_FRONTEND=noninteractive "
            "apt-get -qq install -y nfs-common"
        )

    def _mount(self, ssh, export_path):
        command = f"sudo mount -t nfs -o {MOUNT_OPTIONS} {export_path} {MOUNT_PATH}"
        errors = []

        def _mounted():
            try:
                ssh.exec_command(command)
                return True
            except lib_exc.SSHExecCommandFailed as e:
                errors.append(str(e))
                LOG.info(f"mount failed, will retry: {e}")
                return False

        if not test_utils.call_until_true(_mounted, MOUNT_TIMEOUT, MOUNT_INTERVAL):
            self.fail(f"could not mount {export_path}: {errors[-1:]}")

    @decorators.attr(type="smoke")
    @decorators.attr(type="slow")
    def test_reservable_server_share_mount(self):
        network_name = self.get_resource_name("-storage-network")
        lease = self._reserve_host_and_storage_network(network_name)
        reservation_id = self._get_host_reservation(lease)
        LOG.info(f"got host reservation id {reservation_id}")
        subnet = self._get_storage_subnet(network_name)
        self._add_public_router(subnet)

        share = self._create_share()
        LOG.info(f"created share {share['id']}")
        export_path = self._get_export_path(share["id"])
        rules = self._wait_for_active_access_rule(share["id"])

        keypair = self.create_keypair()
        security_group = self.create_security_group()
        server = self.create_server(
            keypair=keypair,
            wait_until="ACTIVE",
            scheduler_hints={"reservation": reservation_id},
            flavor=CONF.reservation.reservable_flavor_ref,
            networks=[{"uuid": subnet["network_id"]}],
            security_groups=[{"name": security_group["name"]}],
        )
        fip = self.create_floating_ip(server)
        self._assert_rule_covers(rules, fip["fixed_ip_address"])

        ssh = self.get_remote_client(
            fip["floating_ip_address"],
            private_key=keypair["private_key"],
            server=server,
        )
        self._ensure_nfs_client(ssh)
        ssh.exec_command(f"sudo mkdir -p {MOUNT_PATH}")
        self._mount(ssh, export_path)

        source, fstype = ssh.exec_command(
            f"findmnt -n -o SOURCE,FSTYPE --mountpoint {MOUNT_PATH}"
        ).split()
        self.assertEqual(export_path.rstrip("/"), source.rstrip("/"))
        self.assertTrue(fstype.startswith("nfs"), f"mounted as {fstype}")
        LOG.info(f"share mounted from {source} as {fstype}")

        size_bytes = int(
            ssh.exec_command(f"df -B1 --output=size {MOUNT_PATH}").split()[-1]
        )
        self.assertEqual(SHARE_SIZE_GB * 1024**3, size_bytes)

        content = data_utils.rand_name("smoke-share")
        ssh.exec_command(f"echo {content} | sudo tee {MOUNT_PATH}/smoke.txt && sync")
        ssh.exec_command(f"sudo umount {MOUNT_PATH}")

        self._mount(ssh, export_path)
        read_back = ssh.exec_command(f"sudo cat {MOUNT_PATH}/smoke.txt")
        ssh.exec_command(f"sudo umount {MOUNT_PATH}")
        self.assertEqual(content, read_back.strip())
