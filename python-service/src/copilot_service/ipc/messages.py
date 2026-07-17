from pydantic import TypeAdapter

from copilot_service.domain.models import ClientCommand, ServerEvent

CLIENT_COMMAND_ADAPTER: TypeAdapter[ClientCommand] = TypeAdapter(ClientCommand)
SERVER_EVENT_ADAPTER: TypeAdapter[ServerEvent] = TypeAdapter(ServerEvent)


def decode_client_command(value: str | bytes) -> ClientCommand:
    return CLIENT_COMMAND_ADAPTER.validate_json(value)


def decode_server_event(value: str | bytes) -> ServerEvent:
    return SERVER_EVENT_ADAPTER.validate_json(value)
