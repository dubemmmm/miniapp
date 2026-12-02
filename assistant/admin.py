from django.contrib import admin

from .models import ChatConversation, ChatMessage


class ChatMessageInline(admin.TabularInline):
    model = ChatMessage
    fields = ('role', 'content', 'created_at')
    readonly_fields = fields
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(ChatConversation)
class ChatConversationAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'turn_count', 'user', 'last_property', 'lead', 'input_tokens', 'output_tokens')
    list_filter = ('created_at',)
    search_fields = ('client_id', 'user__email', 'messages__content')
    raw_id_fields = ('user', 'last_property', 'lead')
    readonly_fields = ('client_id', 'ip_hash', 'page_url', 'turn_count', 'input_tokens', 'output_tokens',
                       'created_at', 'updated_at')
    inlines = [ChatMessageInline]
