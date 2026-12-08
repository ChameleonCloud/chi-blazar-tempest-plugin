from oslo_log import log as logging
from tempest import config
from tempest.lib import decorators
from tempest.lib.common.utils import data_utils, test_utils

from blazar_tempest_plugin.common.utils import get_server_floating_ip
from blazar_tempest_plugin.tests.scenario.base import ReservationScenarioTest

CONF = config.CONF
LOG = logging.getLogger(__name__)

VOLUME_SIZE_GB = 1
MOUNT_PATH = "/mnt/smoke-volume"


class TestReservableFlavorInstanceVolume(ReservationScenarioTest):
    """Attach a Cinder volume to a VM booted from a flavor reservation.

    1. create a blank volume
    2. make a flavor:instance reservation and wait for the lease to start
    3. boot an instance on the reserved flavor and wait until it is SSHable
    4. attach the volume and wait for it to be in-use
    5. ssh in and check the volume shows up as a new disk of the right
       size, with the volume ID as its serial
    6. format and mount it, write a file, and read it back
    """

    @classmethod
    def skip_checks(cls):
        super().skip_checks()
        if not CONF.service_available.cinder:
            raise cls.skipException("Cinder is not available")
        if not CONF.reservation_feature_enabled.flavor_instance_plugin:
            raise cls.skipException("flavor reservations are not enabled")
        if not CONF.reservation.reservable_vm_flavor:
            raise cls.skipException("reservation.reservable_vm_flavor is not set")

    def _wait_for_new_disk(self, ssh, disks_before):
        new_disks = []

        def _new_disk_appeared():
            new_disks[:] = sorted(set(ssh.list_disks()) - set(disks_before))
            return bool(new_disks)

        if not test_utils.call_until_true(
            _new_disk_appeared, CONF.volume.build_timeout, 5
        ):
            self.fail(
                "attached volume never showed up in the instance; "
                f"disks before attach: {disks_before}"
            )
        self.assertEqual(
            1, len(new_disks), f"expected one new disk, got {new_disks}"
        )
        return new_disks[0]

    @decorators.attr(type="smoke")
    def test_reservable_flavor_server_volume_attach(self):
        volume = self.create_volume(size=VOLUME_SIZE_GB)
        LOG.info(f"created volume {volume['id']}")

        flavor_id = self._get_flavor_id(CONF.reservation.reservable_vm_flavor)
        lease = self._reserve_flavor_host(flavor_id=flavor_id)
        reservation_id = self._get_flavor_reservation(lease)
        LOG.info(f"got reservation id {reservation_id}")

        keypair = self.create_keypair()
        server = self.create_server(
            keypair=keypair,
            wait_until="SSHABLE",
            flavor=reservation_id,
        )
        server = self.servers_client.show_server(server["id"])["server"]
        fip = get_server_floating_ip(server)
        self.assertIsNotNone(fip, "server has no floating IP to ssh to")

        ssh = self.get_remote_client(
            fip, private_key=keypair["private_key"], server=server
        )
        disks_before = ssh.list_disks()

        volume = self.nova_volume_attach(server, volume)
        self.assertEqual("in-use", volume["status"])
        attachments = volume["attachments"]
        self.assertEqual(1, len(attachments))
        self.assertEqual(server["id"], attachments[0]["server_id"])

        disk = self._wait_for_new_disk(ssh, disks_before)
        LOG.info(f"volume {volume['id']} showed up as /dev/{disk}")

        size_bytes = int(ssh.exec_command(f"lsblk -bndo SIZE /dev/{disk}"))
        self.assertEqual(VOLUME_SIZE_GB * 1024**3, size_bytes)

        # virtio-blk truncates the serial to 20 characters
        serial = ssh.exec_command(f"lsblk -ndo SERIAL /dev/{disk}").strip()
        self.assertIn(volume["id"][:20], serial)

        content = data_utils.rand_name("smoke-volume")
        ssh.make_fs(disk)
        ssh.mkdir(MOUNT_PATH)
        ssh.mount(disk, MOUNT_PATH)
        ssh.exec_command(
            f"sudo sh -c 'echo {content} > {MOUNT_PATH}/smoke.txt; sync'"
        )
        ssh.umount(MOUNT_PATH)

        ssh.mount(disk, MOUNT_PATH)
        read_back = ssh.exec_command(f"sudo cat {MOUNT_PATH}/smoke.txt").strip()
        ssh.umount(MOUNT_PATH)
        self.assertEqual(content, read_back)
