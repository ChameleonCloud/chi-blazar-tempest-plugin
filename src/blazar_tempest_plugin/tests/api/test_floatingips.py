from tempest import config
from tempest.lib import decorators
from tempest.lib.exceptions import Forbidden

from blazar_tempest_plugin.services.reservation.floatingip_client import (
    ReservableFloatingIPsClient,
)
from blazar_tempest_plugin.tests.api.base import ReservationApiTest

CONF = config.CONF


class TestReservationFloatingIPsApi(ReservationApiTest):
    """Non admin tests for API! That means that these are read-only."""

    @classmethod
    def skip_checks(cls):
        super().skip_checks()
        if not CONF.reservation_feature_enabled.floatingip_plugin:
            raise cls.skipException("floating IP reservations are not enabled")

    @classmethod
    def setup_clients(cls):
        super().setup_clients()

        cls.client: ReservableFloatingIPsClient
        cls.client = cls.os_primary.reservation.ReservableFloatingIPsClient()

    # Disabled -- since Blazar 2025.1, project members are allowed to list
    # reservable floating IPs by default
    # @decorators.attr(type="smoke")
    @decorators.attr(type=["negative"])
    def test_user_list_floatingips(self):
        """Users should not be permitted to list reservable floating IPs?"""
        self.assertRaises(Forbidden, self.client.list_floatingips)
