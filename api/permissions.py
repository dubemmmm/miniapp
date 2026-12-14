from rest_framework.permissions import BasePermission

from crm.services import crm_role


def is_employee(user):
    profile = getattr(user, 'profile', None) if user.is_authenticated else None
    return bool(profile and profile.is_employee)


class IsCRMUser(BasePermission):
    """Administrators and agents: the same people crm.mixins.CRMAccessMixin lets in."""

    def has_permission(self, request, view):
        return crm_role(request.user) is not None


class IsCRMAdmin(BasePermission):
    """Administrators only (crm.mixins.AdminOnlyMixin)."""

    def has_permission(self, request, view):
        return crm_role(request.user) == 'admin'


class IsEmployee(BasePermission):
    def has_permission(self, request, view):
        return is_employee(request.user)
