from .views import inapp_enabled


def chat(request):
    """`chat_inapp` is True when the in-app assistant answers the chat. Public
    pages only show the widget then; the older n8n chat stays signed-in only."""
    return {'chat_inapp': inapp_enabled()}
