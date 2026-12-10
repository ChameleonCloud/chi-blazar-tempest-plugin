"""Module of ways for a resource to reach a status."""

import time
import socket
import urllib3

from oslo_log import log as logging
from tempest import config
from tempest.lib import exceptions as lib_exc

from blazar_tempest_plugin.common import exceptions as blazar_exceptions

CONF = config.CONF
LOG = logging.getLogger(__name__)


def wait_for_lease_status(leases_client, lease_id, status):
    if isinstance(status, str):
        terminal_status = [status]
    else:
        terminal_status = status

    start = int(time.time())
    while int(time.time()) - start < leases_client.build_timeout:
        lease_body = leases_client.show_lease(lease_id)
        lease = lease_body["lease"]
        current_status = lease["status"]
        if current_status in terminal_status:
            return lease
        if current_status in ["ERROR"]:
            raise blazar_exceptions.LeaseErrorException(lease_id)

        time.sleep(leases_client.build_interval)


def wait_for_lease_deleted(client, lease_id):
    """Wait until show_lease returns 404, meaning Blazar finished deleting it.

    Blazar soft-deletes a lease only after every reservation's on_end cleanup
    has run. If a cleanup step fails, the lease goes to ERROR and stays there,
    so ERROR is reported at once instead of waiting out the timeout.

    Uses [reservation] lease_end_timeout and lease_interval.
    """
    timeout = CONF.reservation.lease_end_timeout
    interval = CONF.reservation.lease_interval

    old_status = None
    start_time = time.time()
    while True:
        try:
            lease_status = client.show_lease(lease_id)["lease"]["status"]
        except lib_exc.NotFound:
            return

        if lease_status != old_status:
            LOG.info(
                'Lease %s status "%s" ==> "%s" after %d second wait',
                lease_id,
                old_status,
                lease_status,
                time.time() - start_time,
            )
        if lease_status == "ERROR":
            raise lib_exc.DeleteErrorException(
                "Blazar's cleanup (on_end) failed while deleting the lease.",
                resource_id=lease_id,
            )

        if time.time() - start_time >= timeout:
            raise lib_exc.TimeoutException(
                "Lease %s still exists %d seconds after it was deleted; "
                "last status was %s" % (lease_id, timeout, lease_status)
            )
        old_status = lease_status
        time.sleep(interval)


def wait_for_lease_termination(client, lease_id, ignore_error=False):
    """Waits for lease to reach termination.

    This can happen either because the lease ended, and moved to status TERMINATED
    or if the lease was deleted before that.
    """
    try:
        body = client.show_lease(lease_id)["lease"]
    except lib_exc.NotFound:
        return
    old_status = body["status"]

    start_time = int(time.time())
    while True:
        time.sleep(client.build_interval)
        try:
            body = client.show_server(lease_id)["server"]
        except lib_exc.NotFound:
            return
        lease_status = body["status"]

        if lease_status != old_status:
            LOG.info(
                'State transition "%s" ==> "%s" after %d second wait',
                old_status,
                lease_status,
                time.time() - start_time,
            )
        if lease_status == "ERROR" and not ignore_error:
            details = "Lease %s failed to delete and is in ERROR status." % lease_id

            raise lib_exc.DeleteErrorException(details, lease_id=lease_id)

        if int(time.time()) - start_time >= client.build_timeout:
            raise lib_exc.TimeoutException
        old_status = lease_status


def wait_for_tcp(port: int, host: str, timeout: float = 60.0) -> None:
    """Wait for tcp port to start responding."""

    start_time = time.perf_counter()
    while True:
        try:
            # If the connection works, we're done. Use context manager to clean up
            with socket.create_connection(address=(host, port), timeout=timeout):
                break
        except (OSError, ConnectionRefusedError) as ex:
            time.sleep(1)
            if time.perf_counter() - start_time >= timeout:
                raise TimeoutError(
                    "Waited too long for the port {} on host {} to start accepting "
                    "connections.".format(port, host)
                ) from ex


def wait_for_http(url: str, timeout: float = 60.0) -> None:
    """Wait for an http endpoint to respond."""
    start_time = time.perf_counter()

    # create dedicated pool manager to avoid side-effects
    poolmgr = urllib3.poolmanager.PoolManager()

    # use our own retry logic, ignoring urllib's
    while True:
        try:
            response = poolmgr.request(
                method="get", url=url, timeout=4.0, retries=False
            )
            break
        except urllib3.exceptions.ConnectTimeoutError as ex:
            time.sleep(1)
            if time.perf_counter() - start_time >= timeout:
                raise TimeoutError(
                    "Waited too long for the url {} to start accepting "
                    "connections.".format(url)
                ) from ex


def _wait_for_server_scheduling(client, server_id: str):
    """Wait for server to finish scheduling, but not active."""

    body = client.show_server(server_id)["server"]
    # store previous state for logging
    old_status = server_status = body.get("status")
    old_task = server_task = body.get("OS-EXT-STS:task_state")
    start_time = int(time.time())
    timeout = client.build_timeout

    while True:
        if server_status == "BUILD":
            if server_task == None:
                pass
            if server_task == "networking":
                pass
            if server_task == "spawning":
                return body

        time.sleep(client.build_interval)

        body = client.show_server(server_id)["server"]
        server_status = body.get("status")
        server_task = body.get("OS-EXT-STS:task_state")
        if (server_status != old_status) or (server_task != old_task):
            LOG.info(
                'State transition "%s" ==> "%s" after %d second wait',
                "/".join((old_status, str(old_task))),
                "/".join((server_status, str(server_task))),
                time.time() - start_time,
            )

        if server_status == "ERROR":
            return body
            # # Fault: {'code': 500, 'created': '2024-12-17T17:55:36Z', 'message': 'No valid host was found. '}.
            # kwargs = {}
            # details = ""
            # if "fault" in body:
            #     details += "Fault: %s." % body["fault"]
            #     kwargs["fault"] = body["fault"]
            # raise blazar_exceptions.BuildErrorException(
            #     details, server_id=server_id, **kwargs
            # )

        timed_out = int(time.time()) - start_time >= timeout
        if timed_out:
            raise lib_exc.TimeoutException()

        old_status = server_status
        old_task = server_task


def wait_for_stack_status(stacks_client, stack_name, stack_id, status):
    """Wait for a Heat stack to reach ``status`` (e.g. CREATE_COMPLETE).

    Raises StackBuildErrorException as soon as the stack reports *_FAILED, with
    Heat's stack_status_reason (which carries the underlying Nova fault).
    """
    start = int(time.time())
    stack = None
    while int(time.time()) - start < stacks_client.build_timeout:
        stack = stacks_client.show_stack(stack_name, stack_id)["stack"]
        current_status = stack["stack_status"]
        if current_status == status:
            return stack
        if current_status.endswith("_FAILED"):
            raise blazar_exceptions.StackBuildErrorException(
                stack_id=stack_id,
                status=current_status,
                reason=stack.get("stack_status_reason"),
            )
        time.sleep(stacks_client.build_interval)

    last_status = stack["stack_status"] if stack else "unknown"
    raise lib_exc.TimeoutException(
        f"Stack {stack_id} did not reach {status} within "
        f"{stacks_client.build_timeout}s (last status: {last_status})"
    )


def wait_for_stack_deletion(stacks_client, stack_name, stack_id):
    """Wait for a Heat stack to be gone (404) or report DELETE_COMPLETE."""
    start = int(time.time())
    while int(time.time()) - start < stacks_client.build_timeout:
        try:
            stack = stacks_client.show_stack(stack_name, stack_id)["stack"]
        except lib_exc.NotFound:
            return
        current_status = stack["stack_status"]
        if current_status == "DELETE_COMPLETE":
            return
        if current_status == "DELETE_FAILED":
            raise blazar_exceptions.StackBuildErrorException(
                stack_id=stack_id,
                status=current_status,
                reason=stack.get("stack_status_reason"),
            )
        time.sleep(stacks_client.build_interval)

    raise lib_exc.TimeoutException(
        f"Stack {stack_id} was not deleted within {stacks_client.build_timeout}s"
    )
