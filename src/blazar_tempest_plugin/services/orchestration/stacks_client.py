"""Minimal Tempest REST client for the Heat (orchestration) v1 API.

The catalog URL for Heat already ends in /v1/<project_id>, so request paths
here are relative to that.
"""

from oslo_serialization import jsonutils as json
from tempest.lib.common import rest_client


class StacksClient(rest_client.RestClient):
    def create_stack(self, name, template, parameters=None, timeout_mins=None):
        """Create a stack. ``template`` may be a HOT YAML string or a dict."""
        post_body = {
            "stack_name": name,
            "template": template,
            "parameters": parameters or {},
        }
        if timeout_mins is not None:
            post_body["timeout_mins"] = timeout_mins
        resp, body = self.post("stacks", json.dumps(post_body))
        self.expected_success(201, resp.status)
        return rest_client.ResponseBody(resp, json.loads(body))

    def show_stack(self, stack_name, stack_id):
        # GET /stacks/<id> answers with a 302 to /stacks/<name>/<id>, so use
        # the full form directly.
        resp, body = self.get(f"stacks/{stack_name}/{stack_id}")
        self.expected_success(200, resp.status)
        return rest_client.ResponseBody(resp, json.loads(body))

    def delete_stack(self, stack_name, stack_id):
        resp, body = self.delete(f"stacks/{stack_name}/{stack_id}")
        self.expected_success(204, resp.status)
        return rest_client.ResponseBody(resp, body)

    def list_resources(self, stack_name, stack_id):
        resp, body = self.get(f"stacks/{stack_name}/{stack_id}/resources")
        self.expected_success(200, resp.status)
        return rest_client.ResponseBody(resp, json.loads(body))
