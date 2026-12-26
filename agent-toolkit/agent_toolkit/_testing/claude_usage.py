import json


def usage_output(limits: dict[str, object] | None) -> str:
    response = {"rate_limits_available": limits is not None, "rate_limits": limits}
    return json.dumps(
        {"type": "control_response", "response": {"subtype": "success", "request_id": "usage", "response": response}}
    )


UNSUPPORTED_OUTPUT = json.dumps(
    {
        "type": "control_response",
        "response": {
            "subtype": "error",
            "request_id": "usage",
            "error": "Unsupported control request subtype: get_usage",
            "error_code": "unsupported_request",
        },
    }
)
