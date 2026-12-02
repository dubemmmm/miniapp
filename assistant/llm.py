"""One visitor message -> one streamed answer, with data lookups in between.

The model is reached through OpenRouter's OpenAI-compatible chat completions
endpoint. `TurnRunner.events()` yields what the browser needs as it happens;
when it finishes, `new_messages` holds the provider-format messages to store.
"""
import json
import logging
import time

import openai
from django.conf import settings

from .prompts import SYSTEM_PROMPT
from .tools import TOOL_SPECS, run_tool

logger = logging.getLogger(__name__)

OPENROUTER_BASE_URL = 'https://openrouter.ai/api/v1'
MAX_ROUNDS = 5          # model calls per visitor message
TURN_DEADLINE = 40      # seconds, whole turn
MAX_OUTPUT_TOKENS = 1500
MAX_CARDS = 6

STATUS_BY_TOOL = {
    'search_properties': 'Searching our listings…',
    'get_property': 'Looking up the details…',
    'get_area_overview': 'Checking the market figures…',
    'list_reports': 'Checking our reports…',
}

UNAVAILABLE = "Sorry, I couldn't get an answer just now. Please try again in a moment."
INTERRUPTED = '[The reply was interrupted before it finished.]'

_client = None


def get_client():
    global _client
    if _client is None:
        _client = openai.OpenAI(
            api_key=settings.OPENROUTER_API_KEY,
            base_url=OPENROUTER_BASE_URL,
            timeout=30.0,
            max_retries=1,
        )
    return _client


class TurnRunner:
    """Runs the model/tool loop for one visitor message.

    `history` is the stored conversation (provider-format dicts, ending with
    the new visitor message). After `events()` is exhausted or closed:
      new_messages   messages to append to the stored history, always ending
                     with an assistant message so the history stays well formed
      text           the visible answer
      property_id    last single development a tool returned, if any
      input_tokens / output_tokens
      failed         True when the visitor was shown an error
    """

    def __init__(self, history, user, client=None):
        self.history = history
        self.user = user
        self.client = client or get_client()
        self.new_messages = []
        self.text = ''
        self.property_id = None
        self.input_tokens = 0
        self.output_tokens = 0
        self.failed = False
        self._cards = {}
        self._finished = False

    # -- public -----------------------------------------------------------

    def events(self):
        started = time.monotonic()
        try:
            yield from self._loop(started)
        except openai.RateLimitError:
            logger.warning('Chat: provider rate limit')
            yield from self._fail()
        except openai.APIStatusError as exc:
            logger.error('Chat: provider returned %s: %s', exc.status_code, exc.message)
            yield from self._fail()
        except openai.APIConnectionError:
            logger.warning('Chat: could not reach the provider', exc_info=True)
            yield from self._fail()
        finally:
            self._close()
            logger.info(
                'Chat turn: %.1fs, %s in / %s out tokens, failed=%s',
                time.monotonic() - started, self.input_tokens, self.output_tokens, self.failed,
            )

    # -- internals --------------------------------------------------------

    def _fail(self):
        self.failed = True
        yield {'type': 'error', 'message': UNAVAILABLE}

    def _close(self):
        """Leave new_messages ending on an assistant message whatever happened
        (provider error, deadline, visitor closed the page mid-answer)."""
        if self._finished:
            return
        partial = self.text.strip()
        self.new_messages.append({
            'role': 'assistant',
            'content': f"{partial}\n{INTERRUPTED}" if partial else INTERRUPTED,
        })
        self._finished = True

    def _loop(self, started):
        messages = [{'role': 'system', 'content': SYSTEM_PROMPT}] + self.history
        for round_no in range(MAX_ROUNDS):
            if time.monotonic() - started > TURN_DEADLINE:
                break
            last_round = round_no == MAX_ROUNDS - 1
            request = {
                'model': settings.CHAT_MODEL,
                'messages': messages + self.new_messages,
                'max_tokens': MAX_OUTPUT_TOKENS,
                'stream': True,
            }
            if not last_round:
                request['tools'] = TOOL_SPECS

            round_text, tool_calls = '', {}
            for chunk in self.client.chat.completions.create(**request):
                usage = getattr(chunk, 'usage', None)
                if usage:
                    self.input_tokens += getattr(usage, 'prompt_tokens', 0) or 0
                    self.output_tokens += getattr(usage, 'completion_tokens', 0) or 0
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if delta is None:
                    continue
                if delta.content:
                    round_text += delta.content
                    self.text += delta.content
                    yield {'type': 'text', 'delta': delta.content}
                for call in delta.tool_calls or []:
                    slot = tool_calls.setdefault(call.index, {'id': '', 'name': '', 'arguments': ''})
                    if call.id:
                        slot['id'] = call.id
                    if call.function:
                        if call.function.name:
                            slot['name'] = call.function.name
                        if call.function.arguments:
                            slot['arguments'] += call.function.arguments
                if time.monotonic() - started > TURN_DEADLINE + 10:
                    break

            calls = [tool_calls[i] for i in sorted(tool_calls) if tool_calls[i]['id'] and tool_calls[i]['name']]
            if not calls:
                if not round_text.strip():
                    # The model ended without an answer; treat as a failure
                    # rather than storing an empty one.
                    yield from self._fail()
                    return
                self.new_messages.append({'role': 'assistant', 'content': round_text})
                self._finished = True
                if self._cards:
                    yield {'type': 'properties', 'cards': list(self._cards.values())[-MAX_CARDS:]}
                yield {'type': 'done'}
                return

            yield {'type': 'status', 'text': STATUS_BY_TOOL.get(calls[0]['name'], 'Checking…')}
            # A round is stored whole: the assistant's request, then every result.
            round_messages = [{
                'role': 'assistant',
                'content': round_text or None,
                'tool_calls': [
                    {'id': c['id'], 'type': 'function',
                     'function': {'name': c['name'], 'arguments': c['arguments'] or '{}'}}
                    for c in calls
                ],
            }]
            for c in calls:
                try:
                    args = json.loads(c['arguments'] or '{}')
                except ValueError:
                    data = {'error': 'Arguments were not valid JSON.'}
                else:
                    result = run_tool(c['name'], args, self.user)
                    data = result.data
                    for card in result.cards:
                        self._cards.pop(card['id'], None)
                        self._cards[card['id']] = card
                    if result.property_id:
                        self.property_id = result.property_id
                round_messages.append({
                    'role': 'tool',
                    'tool_call_id': c['id'],
                    'content': json.dumps(data, ensure_ascii=False, default=str),
                })
            self.new_messages.extend(round_messages)
            if round_text:
                # Text before a lookup ("Let me check…") and the answer after it
                # are separate paragraphs in the widget.
                self.text += '\n\n'
                yield {'type': 'text', 'delta': '\n\n'}

        # Ran out of rounds or time without a final answer.
        yield from self._fail()
