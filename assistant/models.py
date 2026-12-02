import uuid

from django.conf import settings
from django.db import models


class ChatConversation(models.Model):
    """One visitor's chat with the property assistant.

    `client_id` is the random id the widget keeps in the browser; a visitor who
    starts a new chat gets a new id and so a new row.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    client_id = models.CharField(max_length=64, unique=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='chat_conversations',
    )
    ip_hash = models.CharField(max_length=64, blank=True)
    page_url = models.CharField(max_length=300, blank=True, help_text="Page the chat was started on.")
    last_property = models.ForeignKey(
        'properties.Property', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+', help_text="Most recent single property discussed; a hand-off lead is linked to it.",
    )
    lead = models.ForeignKey(
        'crm.Lead', on_delete=models.SET_NULL, null=True, blank=True, related_name='chat_conversations',
    )
    turn_count = models.PositiveIntegerField(default=0, help_text="Visitor messages so far.")
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']

    def __str__(self):
        return f"Chat {self.created_at:%Y-%m-%d %H:%M} ({self.turn_count} messages)"


class ChatMessage(models.Model):
    class Role(models.TextChoices):
        USER = 'user', 'Visitor'
        ASSISTANT = 'assistant', 'Assistant'
        TOOL = 'tool', 'Data lookup'

    conversation = models.ForeignKey(ChatConversation, on_delete=models.CASCADE, related_name='messages')
    role = models.CharField(max_length=10, choices=Role.choices)
    content = models.TextField(blank=True, help_text="Readable text of the message, for the transcript.")
    # The exact message sent to / received from the model. History is rebuilt
    # from these rows in order and never edited afterwards.
    payload = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f"{self.role}: {self.content[:60]}"
