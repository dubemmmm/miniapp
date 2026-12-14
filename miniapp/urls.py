"""
URL configuration for miniapp project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from django.contrib.auth import views as auth_views
from properties.views import custom_logout_view


urlpatterns = [
    path('admin/', admin.site.urls),
    # Mobile app API. Listed before properties.urls, which owns the older
    # /api/... endpoints the website's own pages call.
    path('api/v1/', include('api.urls')),
    # Before properties.urls: the assistant owns /api/chat/ and hands over to
    # the n8n proxy itself when it is switched off.
    path('', include('assistant.urls')),
    path('', include('properties.urls')),
    path('crm/', include('crm.urls')),
    path('login/', auth_views.LoginView.as_view(template_name='login.html', redirect_authenticated_user=True), name='login'),
    path('logout/', custom_logout_view, name='logout'),
    path('accounts/', include('allauth.urls')),  # Allauth URLs (includes Google OAuth)
]
if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
