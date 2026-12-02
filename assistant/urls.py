from django.urls import path

from . import views

urlpatterns = [
    path('api/chat/', views.chat, name='chat_proxy'),
    path('api/chat/lead/', views.chat_lead, name='chat_lead'),
]
