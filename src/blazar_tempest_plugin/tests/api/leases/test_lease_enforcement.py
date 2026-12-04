from tempest.lib import decorators
from tempest.lib.exceptions import BadRequest, Forbidden

from blazar_tempest_plugin.common import utils
from blazar_tempest_plugin.tests.api.base import ReservationApiTest


class TestLeasesEnforcement(ReservationApiTest):
    # Disabled -- this test cannot run as written because the test projects
    # currently must bypass lease length enforcement as they use local keystone projects
    # @decorators.attr(type="smoke")
    @decorators.attr(type=["negative"])
    def test_lease_create_max_duration(self):
        """Try to create a lease that exceeds the enforcement length limit."""
        lease_name = self.get_resource_name("-lease")

        # TODO get max lease duration from config
        end_date = utils.time_offset_to_blazar_string(days=300)

        # Create a lease to start ASAP
        self.assertRaises(
            Forbidden,
            self.create_test_lease,
            lease_name=lease_name,
            start_date="now",
            end_date=end_date,
        )

    # Disabled -- this test cannot run as written because the test projects
    # currently must bypass lease length enforcement as they use local keystone projects
    # @decorators.attr(type="smoke")
    @decorators.attr(type=["negative"])
    def test_lease_extend_max_duration(self):
        """Try to extend a lease past the enforcement length limit."""
        lease_name = self.get_resource_name("-lease")

        # End inside the extension window (currently 48h), so the update is
        # refused for its length rather than for being too early.
        # TODO get lease update window from config
        end_date = utils.time_offset_to_blazar_string(days=1)
        # Create a lease to start ASAP
        lease = self.create_test_lease(
            name=lease_name,
            start_date="now",
            end_date=end_date,
        )

        # TODO get max lease duration from config
        new_end_date = utils.time_offset_to_blazar_string(days=300)

        # Blazar returns 400 for enforcement failures on update (403 on create)
        self.assertRaises(
            BadRequest,
            self.leases_client.update_lease,
            lease["id"],
            end_date=new_end_date,
        )

    # Disabled -- this test cannot run as written because the test projects
    # currently must bypass lease length enforcement as they use local keystone projects
    # @decorators.attr(type="smoke")
    @decorators.attr(type=["negative"])
    def test_lease_update_before_allowed(self):
        """Create a maximum length lease, and try to extend it before it would be allowed."""
        lease_name = self.get_resource_name("-lease")
        end_date = utils.time_offset_to_blazar_string(days=6)
        new_end_date = utils.time_offset_to_blazar_string(days=7)
        # Create a lease to start ASAP
        lease = self.create_test_lease(
            name=lease_name,
            start_date="now",
            end_date=end_date,
        )

        # Blazar returns 400 for enforcement failures on update (403 on create)
        self.assertRaises(
            BadRequest,
            self.leases_client.update_lease,
            lease["id"],
            end_date=new_end_date,
        )
