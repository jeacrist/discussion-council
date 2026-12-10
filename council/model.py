"""Model client: ModelClient, ModelError, model request constants."""

import json
import urllib.error
import urllib.request

MODEL_MAX_TOKENS = 4096
MODEL_TIMEOUT_SECONDS = 120
MODEL_PREFLIGHT_TIMEOUT = 5
# Backstop only: the tool-call budget and the wall-clock kill switch should
# stop any runaway seat long before this many model requests.
MODEL_TURN_SAFETY_LIMIT = 50


class ModelError(RuntimeError):
    """The model endpoint could not be reached or returned an unusable reply."""


class ModelClient:
    """Minimal OpenAI-compatible client: stdlib only, one POST per turn."""

    def __init__(self, base_url, model):
        self.base_url = base_url.rstrip("/")
        self.model = model

    def chat(self, messages, tools=None, timeout=MODEL_TIMEOUT_SECONDS):
        """Send one chat-completion request; return the first choice.

        Transport problems and malformed replies raise ``ModelError``; the
        caller decides what a failed turn means. ``timeout`` bounds the
        request in seconds so a run deadline can shrink it.
        """
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.0,
            "max_tokens": MODEL_MAX_TOKENS,
        }
        if tools:
            payload["tools"] = tools
        request = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(
                request, timeout=timeout
            ) as response:
                data = json.loads(response.read())
        except urllib.error.HTTPError as error:
            snippet = error.read(512).decode("utf-8", "replace").strip()
            raise ModelError(
                "model endpoint returned HTTP %s: %s" % (error.code, snippet)
            )
        except (urllib.error.URLError, OSError, TimeoutError) as error:
            raise ModelError("model endpoint unreachable: %s" % error)
        choices = data.get("choices") if isinstance(data, dict) else None
        if not choices:
            raise ModelError("model response had no choices: %r" % (data,))
        return choices[0]

    def preflight(self):
        """Confirm the endpoint answers before any side effect.

        A 2xx JSON reply passes; everything else raises ``ModelError``. Called
        before Redis starts so an unreachable endpoint is a clean exit 2.
        """
        request = urllib.request.Request(self.base_url + "/models")
        try:
            with urllib.request.urlopen(
                request, timeout=MODEL_PREFLIGHT_TIMEOUT
            ) as response:
                json.loads(response.read())
        except urllib.error.HTTPError as error:
            raise ModelError(
                "model endpoint returned HTTP %s on /models" % error.code
            )
        except ValueError as error:
            raise ModelError("model endpoint returned unusable JSON: %s" % error)
        except (urllib.error.URLError, OSError, TimeoutError) as error:
            raise ModelError("model endpoint unreachable: %s" % error)