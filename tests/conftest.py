import os

# Keep a developer's real gateway settings out of the tests.
for name in ("N8N_WEBHOOK_URL", "GATEWAY_MODE", "GATEWAY_STATE_DIR", "GATEWAY_APPROVAL_KEY"):
    os.environ.pop(name, None)
