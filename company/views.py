from typing import cast

from django.db import transaction
from django.db.models import Count, Prefetch
from django.http import Http404
from django.utils.translation import gettext_lazy as _
from rest_framework import permissions
from rest_framework import status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from account.models import CustomUser, Membership, Role
from core.constants import ROLE_CAISSIER, ROLES_RESTRICTED
from core.permissions import can_delete, can_update, can_view
from core.pagination import CustomPagination
from stock.services import ensure_company_stock_ready
from .filters import CompanyFilter
from .models import Company
from .serializers import (
    CompanySerializer,
    CompanyDetailSerializer,
    ManagedByItemSerializer,
    CompanyListSerializer,
    CompanyBasicListSerializer,
)


def _is_admin_for_company(user, company):
    """Check if user has admin (isAdmin=True) membership for the company."""
    return Membership.objects.filter(
        user=user, company=company, user__is_staff=True
    ).exists()


def _has_staff_company_access(user):
    return user.is_staff or user.is_superuser


class CompanyListCreateView(APIView):
    permission_classes = (permissions.IsAdminUser,)

    @staticmethod
    def get(request, *args, **kwargs):
        pagination = request.query_params.get("pagination", "false").lower() == "true"
        # Only show companies where user has isAdmin membership
        queryset = Company.objects.filter(
            memberships__user=request.user,
            memberships__user__is_staff=True,
            suspended=False,
        )
        if pagination:
            paginator = CustomPagination()
            filterset = CompanyFilter(request.GET, queryset=queryset)
            queryset = filterset.qs.order_by("-id")
            page = paginator.paginate_queryset(queryset, request)
            serializer = CompanyListSerializer(
                page, many=True, context={"request": request}
            )
            return paginator.get_paginated_response(serializer.data)
        else:
            serializer = CompanyListSerializer(
                queryset, many=True, context={"request": request}
            )
            return Response(serializer.data, status=status.HTTP_200_OK)

    @staticmethod
    @transaction.atomic
    def post(request, *args, **kwargs):
        # Check if user is trying to create a company with a non-Caissier role
        # We need to verify if they already have memberships and what role
        # Check if any membership is Commercial or other restricted role
        for membership in Membership.objects.filter(user=request.user).select_related(
            "role"
        ):
            if membership.role.name in ROLES_RESTRICTED:
                raise PermissionDenied(
                    detail=_("Vous n'avez pas les droits pour créer une société.")
                )

        serializer = CompanySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            admin_group = Role.objects.get(name=ROLE_CAISSIER)
        except Role.DoesNotExist:
            raise PermissionDenied(
                detail=_(
                    "Le groupe 'Caissier' n'existe pas. Un super‑utilisateur doit le créer et assigner les rôles."
                )
            )

        company = serializer.save()
        Membership.objects.create(
            company=company,
            user=request.user,
            role=admin_group,
            can_validate_factures=True,
            can_change_document_status=True,
        )

        if company.stock_management_enabled:
            ensure_company_stock_ready(company)

        managed_by = request.data.get("managed_by")
        if managed_by:
            managed_by_serializer = ManagedByItemSerializer(data=managed_by, many=True)
            managed_by_serializer.is_valid(raise_exception=True)
            CompanyDetailSerializer.update_memberships(
                company, managed_by_serializer.validated_data
            )

        response_serializer = CompanyDetailSerializer(
            company, context={"request": request}
        )
        return Response(response_serializer.data, status=status.HTTP_201_CREATED)


class CompanyDetailEditDeleteView(APIView):
    permission_classes = (permissions.IsAuthenticated,)

    def get_permissions(self):
        if self.request.method == "GET":
            return [permissions.IsAuthenticated()]
        return [permissions.IsAdminUser()]

    def get_object(self, pk, require_admin=True):
        user = cast(CustomUser, self.request.user)
        try:
            company = Company.objects.get(pk=pk)
        except Company.DoesNotExist:
            raise Http404(_("Aucune entreprise ne correspond à la requête."))

        if require_admin:
            if not (
                _has_staff_company_access(user) or _is_admin_for_company(user, company)
            ):
                raise PermissionDenied(
                    detail=_(
                        "Seuls les administrateurs peuvent accéder à cette société."
                    )
                )
            return company

        if not (_has_staff_company_access(user) or can_view(user, company.id)):
            raise PermissionDenied(detail=_("Vous n'avez pas accès à cette société."))

        return company

    def get(self, request, pk, *args, **kwargs):
        company = self.get_object(pk, require_admin=False)
        if _has_staff_company_access(request.user) or _is_admin_for_company(
            request.user, company
        ):
            serializer = CompanyDetailSerializer(company, context={"request": request})
        else:
            serializer = CompanyBasicListSerializer(
                company, context={"request": request}
            )
        return Response(serializer.data, status=status.HTTP_200_OK)

    @transaction.atomic
    def put(self, request, pk, *args, **kwargs):
        company = self.get_object(pk, require_admin=True)
        was_stock_enabled = company.stock_management_enabled

        # Check if user has update permission
        if not (
            _has_staff_company_access(request.user)
            or can_update(request.user, company.id)
        ):
            raise PermissionDenied(
                detail=_("Vous n'avez pas les droits pour modifier cette société.")
            )

        serializer = CompanyDetailSerializer(
            company, data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        if was_stock_enabled and not serializer.validated_data.get(
            "stock_management_enabled", True
        ):
            raise ValidationError(
                {
                    "stock_management_enabled": _(
                        "La gestion de stock ne peut plus être désactivée après son activation."
                    )
                }
            )
        company = serializer.save()
        if company.stock_management_enabled and not was_stock_enabled:
            ensure_company_stock_ready(company)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def delete(self, request, pk, *args, **kwargs):
        company = self.get_object(pk, require_admin=True)

        # Check if user has deleted permission
        if not (
            _has_staff_company_access(request.user)
            or can_delete(request.user, company.id)
        ):
            raise PermissionDenied(
                detail=_("Vous n'avez pas les droits pour supprimer cette société.")
            )

        # Suspend the company instead of deleting
        company.suspended = True
        company.save(update_fields=["suspended"])
        return Response(status=status.HTTP_204_NO_CONTENT)


class BulkSuspendCompaniesView(APIView):
    permission_classes = (permissions.IsAdminUser,)

    @staticmethod
    def post(request, *args, **kwargs):
        ids = request.data.get("ids", [])
        if not isinstance(ids, list) or len(ids) == 0:
            return Response(
                {"detail": _("Aucun identifiant fourni.")},
                status=status.HTTP_400_BAD_REQUEST,
            )

        companies = Company.objects.filter(
            pk__in=ids,
            memberships__user=request.user,
            memberships__user__is_staff=True,
            suspended=False,
        )

        suspended_count = 0
        for company in companies:
            if can_delete(request.user, company.id):
                company.suspended = True
                company.save(update_fields=["suspended"])
                suspended_count += 1

        return Response(
            {"suspended": suspended_count},
            status=status.HTTP_200_OK,
        )


class CompaniesByUserView(APIView):
    permission_classes = (permissions.IsAuthenticated,)

    @staticmethod
    def get(request, *args, **kwargs):
        queryset = (
            Company.objects.filter(memberships__user=request.user, suspended=False)
            .annotate(_client_count=Count("clients"))
            .prefetch_related(
                Prefetch(
                    "memberships",
                    queryset=Membership.objects.filter(
                        user=request.user
                    ).select_related("role"),
                    to_attr="_user_memberships",
                )
            )
            .order_by("-_client_count")
        )
        serializer = CompanyBasicListSerializer(
            queryset, many=True, context={"request": request}
        )
        return Response(serializer.data, status=status.HTTP_200_OK)
