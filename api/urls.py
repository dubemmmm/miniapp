from django.urls import path
from rest_framework_simplejwt.views import TokenRefreshView

from . import views_auth as auth
from . import views_crm as crm
from . import views_markets as markets
from . import views_properties as props

app_name = 'api'

urlpatterns = [
    # Account
    path('auth/login/', auth.LoginView.as_view(), name='login'),
    path('auth/refresh/', TokenRefreshView.as_view(), name='refresh'),
    path('auth/logout/', auth.LogoutView.as_view(), name='logout'),
    path('auth/register/', auth.RegisterView.as_view(), name='register'),
    path('auth/invitation/', auth.InvitationCheckView.as_view(), name='invitation_check'),
    path('auth/password/reset/', auth.PasswordResetView.as_view(), name='password_reset'),
    path('auth/password/', auth.PasswordChangeView.as_view(), name='password_change'),
    path('me/', auth.MeView.as_view(), name='me'),

    # Browsing
    path('home/', props.HomeView.as_view(), name='home'),
    path('meta/', props.MetaView.as_view(), name='meta'),
    path('properties/', props.PropertyListView.as_view(), name='property_list'),
    path('properties/map/', props.PropertyMapView.as_view(), name='property_map'),
    path('properties/<int:pk>/', props.PropertyDetailView.as_view(), name='property_detail'),
    path('properties/<int:pk>/favorite/', props.FavoriteView.as_view(), name='favorite'),
    path('properties/<int:pk>/unlock/', props.UnlockLocationView.as_view(), name='unlock'),
    path('properties/<int:pk>/enquiries/', props.EnquiryView.as_view(), name='enquiry'),
    path('properties/<int:pk>/review/', props.MarkReviewedView.as_view(), name='mark_reviewed'),
    path('properties/<int:pk>/featured/', props.FeaturedView.as_view(), name='featured'),
    path('favorites/', props.FavoriteListView.as_view(), name='favorite_list'),
    path('requests/', props.GeneralRequestView.as_view(), name='general_request'),
    path('agents/', props.AgentListView.as_view(), name='agent_list'),
    path('agents/<slug:slug>/', props.AgentDetailView.as_view(), name='agent_detail'),
    path('neighbourhoods/', markets.NeighbourhoodListView.as_view(), name='neighbourhood_list'),
    path('neighbourhoods/<slug:slug>/', markets.NeighbourhoodDetailView.as_view(), name='neighbourhood_detail'),
    path('compare/', markets.ComparisonListView.as_view(), name='comparison_list'),
    path('compare/<slug:pair>/', markets.ComparisonDetailView.as_view(), name='comparison_detail'),
    path('reports/', props.ReportListView.as_view(), name='report_list'),
    path('reports/<slug:slug>/download/', props.ReportDownloadView.as_view(), name='report_download'),

    # CRM (agents and administrators)
    path('crm/summary/', crm.LeadSummaryView.as_view(), name='crm_summary'),
    path('crm/leads/', crm.LeadListView.as_view(), name='lead_list'),
    path('crm/leads/<uuid:pk>/', crm.LeadDetailView.as_view(), name='lead_detail'),
    path('crm/leads/<uuid:pk>/status/', crm.LeadStatusView.as_view(), name='lead_status'),
    path('crm/leads/<uuid:pk>/reassign/', crm.LeadReassignView.as_view(), name='lead_reassign'),
    path('crm/leads/<uuid:pk>/activity/', crm.LeadActivityView.as_view(), name='lead_activity'),
    path('crm/leads/<uuid:pk>/followups/', crm.LeadFollowUpView.as_view(), name='lead_followup'),
    path('crm/agents/', crm.AgentWorkloadView.as_view(), name='crm_agents'),
    path('crm/availability/', crm.AvailabilityView.as_view(), name='crm_availability'),
]
