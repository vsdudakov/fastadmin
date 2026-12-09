import inspect
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from io import BytesIO, StringIO
from typing import Any, cast
from uuid import UUID

import jwt
from asgiref.sync import sync_to_async

from fastadmin.api.exceptions import AdminApiException
from fastadmin.api.helpers import build_query_filters
from fastadmin.api.schemas import (
    ChangePasswordInputSchema,
    ExportFormat,
    ExportInputSchema,
    ListQuerySchema,
    SignInInputSchema,
)
from fastadmin.models.base import InlineModelAdmin, ModelAdmin
from fastadmin.models.helpers import (
    generate_models_schema,
    get_admin_model,
    get_admin_models,
    get_admin_or_admin_inline_model,
)
from fastadmin.models.schemas import (
    ActionInputSchema,
    ActionResponseSchema,
    ConfigurationSchema,
    ModelSchema,
    WidgetActionInputSchema,
    WidgetActionResponseSchema,
)
from fastadmin.settings import settings

logger = logging.getLogger(__name__)


def is_allowed_field_or_path(field: str, allowed_fields: set[str]) -> bool:
    """Allow direct fields and nested paths from allowed base fields."""
    if field in allowed_fields:
        return True
    base_field = field.split("__", 1)[0]
    return base_field in allowed_fields


async def get_user_id_from_session_id(session_id: str | None) -> UUID | int | None:
    """This method is used to get user id from session_id.

    :param session_id: A session id.
    :return: A user id or None.
    """
    if not session_id:
        return None

    admin_model = get_admin_model(settings.ADMIN_USER_MODEL)
    if not admin_model:
        return None

    # An empty/unset secret makes HS256 signatures trivially forgeable, so refuse
    # to validate any token rather than accept one signed with a blank key.
    if not settings.ADMIN_SECRET_KEY:
        return None

    try:
        token_payload = jwt.decode(session_id, settings.ADMIN_SECRET_KEY, algorithms=["HS256"])
    except jwt.PyJWTError:
        return None

    session_expired_at = token_payload.get("session_expired_at")
    if not session_expired_at:
        return None

    if datetime.fromisoformat(session_expired_at).replace(tzinfo=UTC) < datetime.now(UTC):
        return None

    user_id = token_payload.get("user_id")
    if user_id is None:
        return None

    # sign_in stores a UUID user id as a string, so turn it back into a UUID.
    # ORMs such as SQLAlchemy cannot look up a UUID primary key by its string form.
    if isinstance(user_id, str):
        try:
            user_id = UUID(user_id)
        except ValueError:
            return None

    if not await admin_model.get_obj(user_id):
        return None

    return user_id


# Filter lookups a request may use. Anything else (e.g. regex, startswith, or a
# relation-spanning "groups__name__icontains") is rejected so it cannot become a
# side-channel oracle over columns the admin never displays.
ALLOWED_FILTER_CONDITIONS = frozenset({"exact", "in", "lt", "lte", "gt", "gte", "contains", "icontains"})


class ApiService:
    @staticmethod
    def _clamp_query_limits(query_params: ListQuerySchema) -> None:
        """Bound offset/limit so a crafted request cannot dump/DoS a table."""
        if query_params.offset is None or query_params.offset < 0:
            query_params.offset = 0
        max_limit = settings.ADMIN_QUERY_MAX_LIMIT
        if query_params.limit is None or query_params.limit < 0 or query_params.limit > max_limit:
            query_params.limit = max_limit

    @staticmethod
    def _validate_filters(admin_model: Any, filters: dict, exclude_filter_fields: tuple, fields: set) -> None:
        """Validate filter keys against an allowlist and permitted lookups.

        The filterable field set is ``list_filter`` when the admin defines it,
        otherwise the serialized field set; the lookup suffix must be one of
        ALLOWED_FILTER_CONDITIONS. Relation (m2m) fields only support pk
        equality/membership, so other lookups are rejected here instead of
        failing (or silently degrading) inside the ORM adapters.
        """
        list_filter = getattr(admin_model, "list_filter", ())
        allowlist = set(list_filter) if list_filter else fields
        m2m_fields = {f.name for f in admin_model.get_model_fields_with_widget_types() if f.is_m2m}
        for k in filters:
            if k in exclude_filter_fields:
                continue
            field, _, condition = k.partition("__")
            if condition and condition not in ALLOWED_FILTER_CONDITIONS:
                raise AdminApiException(422, detail=f"Filter by {k} is not allowed")
            if field not in allowlist:
                raise AdminApiException(422, detail=f"Filter by {k} is not allowed")
            if field in m2m_fields and condition and condition not in ("exact", "in"):
                raise AdminApiException(422, detail=f"Filter by {k} is not allowed")

    @staticmethod
    def _bind_admin_context(
        admin_model: ModelAdmin | InlineModelAdmin | Any, request: Any | None, user: Any | None
    ) -> None:
        if hasattr(admin_model, "set_context"):
            admin_model.set_context(request=request, user=user)

    async def _get_authenticated_user(self, session_id: str | None) -> tuple[UUID | int, Any | None]:
        current_user_id = await get_user_id_from_session_id(session_id)
        if not current_user_id:
            raise AdminApiException(401, detail="User is not authenticated.")

        admin_user_model = get_admin_model(settings.ADMIN_USER_MODEL)
        current_user = (
            await admin_user_model.get_obj(current_user_id)
            if admin_user_model and hasattr(admin_user_model, "get_obj")
            else None
        )
        return current_user_id, current_user

    @staticmethod
    async def _require_permission(admin_model: Any, permission: str, user_id: UUID | int | None) -> None:
        """Enforce a model-admin permission hook server-side.

        The has_*_permission hooks gate the UI, but every mutating endpoint must
        also enforce them so a crafted request cannot bypass a disabled action.
        """
        check = getattr(admin_model, permission, None)
        if check is None:
            return
        if not await check(user_id=user_id):
            raise AdminApiException(403, detail="You do not have permission to perform this action.")

    async def sign_in(
        self,
        session_id: str | None,
        payload: SignInInputSchema,
        request: Any | None = None,
    ) -> str:
        model = settings.ADMIN_USER_MODEL
        admin_model = get_admin_model(model)

        if not admin_model:
            raise AdminApiException(401, detail=f"{model} model is not registered.")

        if not settings.ADMIN_SECRET_KEY:
            raise AdminApiException(500, detail="Server misconfiguration: ADMIN_SECRET_KEY is not set.")

        if inspect.iscoroutinefunction(admin_model.authenticate):
            authenticate_fn = admin_model.authenticate
        else:
            authenticate_fn = sync_to_async(admin_model.authenticate)  # type: ignore [arg-type]

        self._bind_admin_context(admin_model, request=request, user=None)
        user_id = await authenticate_fn(payload.username, payload.password)

        if isinstance(user_id, bool) or not isinstance(user_id, int | UUID):
            raise AdminApiException(401, detail="Invalid credentials.")

        now = datetime.now(UTC)
        session_expired_at = now + timedelta(seconds=settings.ADMIN_SESSION_EXPIRED_AT)
        if isinstance(user_id, UUID):
            user_id = str(user_id)
        return jwt.encode(
            {
                "user_id": user_id,
                "session_expired_at": session_expired_at.isoformat(),
            },
            settings.ADMIN_SECRET_KEY,
            algorithm="HS256",
        )

    async def sign_out(
        self,
        session_id: str | None,
        request: Any | None = None,
    ) -> bool:
        _current_user_id, _current_user = await self._get_authenticated_user(session_id)

        return True

    async def list(
        self,
        session_id: str | None,
        model: str,
        search: str | None = None,
        sort_by: str | None = None,
        filters: dict | None = None,
        offset: int | None = 0,
        limit: int | None = 10,
        request: Any | None = None,
    ) -> tuple[list[dict], int]:
        _current_user_id, current_user = await self._get_authenticated_user(session_id)

        query_params = ListQuerySchema(
            search=search,
            sort_by=sort_by,
            filters=filters or {},
            offset=offset,
            limit=limit,
        )
        self._clamp_query_limits(query_params)

        admin_model = get_admin_or_admin_inline_model(model)
        if not admin_model:
            raise AdminApiException(404, detail=f"{model} model is not registered.")
        self._bind_admin_context(admin_model, request=request, user=current_user)

        # validations
        fields = set(admin_model.get_fields_for_serialize())

        if query_params.search and admin_model.search_fields:
            for field in admin_model.search_fields:
                if not is_allowed_field_or_path(field, fields):
                    raise AdminApiException(422, detail=f"Search by {field} is not allowed")

        exclude_filter_fields = ("search", "sort_by", "offset", "limit")
        query_filters: dict[tuple[str, str], bool | str | list | None] | None = None
        if query_params.filters:
            self._validate_filters(admin_model, query_params.filters, exclude_filter_fields, fields)
            query_filters = build_query_filters(
                query_params.filters,
                admin_model.get_model_fields_with_widget_types(),
                exclude_filter_fields,
            )

        if query_params.sort_by:
            if query_params.sort_by.strip("-") not in fields:
                raise AdminApiException(422, detail=f"Sort by {query_params.sort_by} is not allowed")
        elif admin_model.ordering:
            for ordering_field in admin_model.ordering:
                if not is_allowed_field_or_path(ordering_field.strip("-"), fields):
                    raise AdminApiException(422, detail=f"Sort by {ordering_field} is not allowed")

        if admin_model.list_select_related:
            for field in admin_model.list_select_related:
                if field not in fields:
                    raise AdminApiException(422, detail=f"Select related by {field} is not allowed")

        return await admin_model.get_list(
            offset=query_params.offset,
            limit=query_params.limit,
            search=query_params.search,
            sort_by=query_params.sort_by,
            filters=query_filters,
        )

    async def get(
        self,
        session_id: str | None,
        model: str,
        id: UUID | int | str,
        request: Any | None = None,
    ) -> dict:
        _current_user_id, current_user = await self._get_authenticated_user(session_id)

        admin_model = get_admin_or_admin_inline_model(model)
        if not admin_model:
            raise AdminApiException(404, detail=f"{model} model is not registered.")
        self._bind_admin_context(admin_model, request=request, user=current_user)

        try:
            obj = await admin_model.get_obj(id)
        except Exception as e:
            logger.error("Error getting %s %s: %s", model, id, e)
            raise AdminApiException(500, detail=f"Error getting {model}.") from e
        if not obj:
            raise AdminApiException(404, detail=f"{model} not found.")
        return obj

    async def add(
        self,
        session_id: str | None,
        model: str,
        payload: dict,
        request: Any | None = None,
    ) -> dict:
        current_user_id, current_user = await self._get_authenticated_user(session_id)

        admin_model = get_admin_or_admin_inline_model(model)
        if not admin_model:
            raise AdminApiException(404, detail=f"{model} model is not registered.")
        self._bind_admin_context(admin_model, request=request, user=current_user)
        await self._require_permission(admin_model, "has_add_permission", current_user_id)
        try:
            return await admin_model.save_model(None, payload)  # ty: ignore[invalid-explicit-return]
        except AdminApiException:
            raise
        except Exception as e:
            logger.error("Error adding %s: %s", model, e)
            raise AdminApiException(500, detail=f"Error adding {model}.") from e

    async def change_password(
        self,
        session_id: str | None,
        id: UUID | int | str,
        payload: dict,
        request: Any | None = None,
    ) -> None:
        current_user_id, current_user = await self._get_authenticated_user(session_id)

        admin_model = get_admin_model(settings.ADMIN_USER_MODEL)
        if not admin_model:
            raise AdminApiException(404, detail=f"{settings.ADMIN_USER_MODEL} model is not registered.")
        self._bind_admin_context(admin_model, request=request, user=current_user)

        # Users may change their own password; changing anyone else's requires the
        # user-model change permission. Without this a signed-in user could reset a
        # superuser's password (account takeover).
        if str(id) != str(current_user_id):
            await self._require_permission(admin_model, "has_change_permission", current_user_id)

        payload = ChangePasswordInputSchema(**payload)
        if payload.password != payload.confirm_password:
            raise AdminApiException(422, detail="Passwords do not match")

        if not hasattr(admin_model, "change_password"):
            raise AdminApiException(
                404, detail=f"{settings.ADMIN_USER_MODEL} admin class has no change_password method."
            )

        try:
            user = await admin_model.get_obj(id)
        except Exception as e:
            logger.error("Error getting %s %s: %s", settings.ADMIN_USER_MODEL, id, e)
            raise AdminApiException(500, detail=f"Error getting {settings.ADMIN_USER_MODEL}.") from e
        if not user:
            raise AdminApiException(404, detail=f"{settings.ADMIN_USER_MODEL} not found.")

        try:
            if inspect.iscoroutinefunction(admin_model.change_password):
                change_password_fn = admin_model.change_password
            else:
                change_password_fn = sync_to_async(admin_model.change_password)  # type: ignore [arg-type]
            await change_password_fn(id, payload.password)
        except (ValueError, TypeError):
            raise AdminApiException(404, detail=f"{settings.ADMIN_USER_MODEL} not found.") from None

    async def change(
        self,
        session_id: str | None,
        model: str,
        id: UUID | int | str,
        payload: dict,
        request: Any | None = None,
    ) -> dict:
        current_user_id, current_user = await self._get_authenticated_user(session_id)

        admin_model = get_admin_or_admin_inline_model(model)
        if not admin_model:
            raise AdminApiException(404, detail=f"{model} model is not registered.")
        self._bind_admin_context(admin_model, request=request, user=current_user)
        await self._require_permission(admin_model, "has_change_permission", current_user_id)

        try:
            obj = await admin_model.save_model(id, payload)
        except AdminApiException:
            raise
        except Exception as e:
            logger.error("Error changing %s %s: %s", model, id, e)
            raise AdminApiException(500, detail=f"Error changing {model}.") from e
        if not obj:
            raise AdminApiException(404, detail=f"{model} not found.")
        return obj

    async def upload_file(
        self,
        session_id: str | None,
        model: str,
        field_name: str,
        file_name: str,
        file_content: bytes,
        id: UUID | int | str | None = None,
        request: Any | None = None,
    ) -> str:
        _current_user_id, current_user = await self._get_authenticated_user(session_id)

        admin_model = get_admin_or_admin_inline_model(model)
        if not admin_model:
            raise AdminApiException(404, detail=f"{model} model is not registered.")
        self._bind_admin_context(admin_model, request=request, user=current_user)

        try:
            obj = await admin_model.orm_get_obj(id) if id is not None else None
            if id is not None and obj is None:
                raise AdminApiException(404, detail=f"{model} with id {id} not found.")

            if inspect.iscoroutinefunction(admin_model.upload_file):
                upload_file_fn = admin_model.upload_file
            else:
                upload_file_fn = sync_to_async(admin_model.upload_file)  # type: ignore [arg-type]

            return await upload_file_fn(  # ty: ignore[invalid-explicit-return]
                field_name,
                file_name,
                file_content,
                obj=obj,
            )
        except AdminApiException:
            raise
        except Exception as e:
            logger.error("Error uploading file for %s: %s", model, e)
            raise AdminApiException(500, detail=f"Error uploading file for {model}.") from e

    async def export(
        self,
        session_id: str | None,
        model: str,
        payload: ExportInputSchema,
        search: str | None = None,
        sort_by: str | None = None,
        filters: dict | None = None,
        request: Any | None = None,
    ) -> tuple[str, str, StringIO | BytesIO | None]:
        current_user_id, current_user = await self._get_authenticated_user(session_id)

        query_params = ListQuerySchema(
            search=search,
            sort_by=sort_by,
            filters=filters or {},
            offset=payload.offset,
            limit=payload.limit,
        )
        self._clamp_query_limits(query_params)

        admin_model = get_admin_or_admin_inline_model(model)
        if not admin_model:
            raise AdminApiException(404, detail=f"{model} model is not registered.")
        self._bind_admin_context(admin_model, request=request, user=current_user)
        await self._require_permission(admin_model, "has_export_permission", current_user_id)

        # Reject an unsupported/null format up front: otherwise get_export returns
        # None and the framework layer wraps None in a StreamingResponse and 500s.
        if payload.format not in (ExportFormat.CSV, ExportFormat.JSON):
            raise AdminApiException(422, detail="Unsupported export format.")

        # validations
        fields = set(admin_model.get_fields_for_serialize())

        if query_params.search and admin_model.search_fields:
            for field in admin_model.search_fields:
                if not is_allowed_field_or_path(field, fields):
                    raise AdminApiException(422, detail=f"Search by {field} is not allowed")

        exclude_filter_fields = ("search", "sort_by", "offset", "limit")
        query_filters: dict[tuple[str, str], bool | str | list | None] | None = None
        if query_params.filters:
            self._validate_filters(admin_model, query_params.filters, exclude_filter_fields, fields)
            query_filters = build_query_filters(
                query_params.filters,
                admin_model.get_model_fields_with_widget_types(),
                exclude_filter_fields,
            )

        if query_params.sort_by:
            if query_params.sort_by.strip("-") not in fields:
                raise AdminApiException(422, detail=f"Sort by {query_params.sort_by} is not allowed")
        elif admin_model.ordering:
            for ordering_field in admin_model.ordering:
                if not is_allowed_field_or_path(ordering_field.strip("-"), fields):
                    raise AdminApiException(422, detail=f"Sort by {ordering_field} is not allowed")

        # payload.format is guaranteed to be CSV or JSON by the guard above.
        if payload.format == ExportFormat.CSV:
            content_type = "text/csv"
            file_name = f"{model}.csv"
        else:
            content_type = "text/plain"
            file_name = f"{model}.json"
        return (
            file_name,
            content_type,
            await admin_model.get_export(
                payload.format,
                offset=query_params.offset,
                limit=query_params.limit,
                search=query_params.search,
                sort_by=query_params.sort_by,
                filters=query_filters,
            ),
        )

    async def delete(
        self,
        session_id: str | None,
        model: str,
        id: UUID | int | str,
        request: Any | None = None,
    ) -> UUID | int | str:
        current_user_id, current_user = await self._get_authenticated_user(session_id)

        admin_model = get_admin_or_admin_inline_model(model)
        if not admin_model:
            raise AdminApiException(404, detail=f"{model} model is not registered.")
        self._bind_admin_context(admin_model, request=request, user=current_user)
        await self._require_permission(admin_model, "has_delete_permission", current_user_id)

        if str(current_user_id) == str(id) and model == settings.ADMIN_USER_MODEL:
            raise AdminApiException(403, detail="You cannot delete yourself.")
        try:
            await admin_model.delete_model(id)
        except Exception as e:
            logger.error("Error deleting %s %s: %s", model, id, e)
            raise AdminApiException(500, detail=f"Error deleting {model}.") from e
        return id

    async def action(
        self,
        session_id: str | None,
        model: str,
        action: str,
        payload: ActionInputSchema,
        request: Any | None = None,
    ) -> ActionResponseSchema | None:
        current_user_id, current_user = await self._get_authenticated_user(session_id)

        admin_model = get_admin_or_admin_inline_model(model)
        if not admin_model:
            raise AdminApiException(404, detail=f"{model} model is not registered.")
        self._bind_admin_context(admin_model, request=request, user=current_user)
        # Actions run bulk mutations over the selected ids, so they must be gated
        # server-side — otherwise a read-only admin could mutate records through a
        # registered action. has_action_permission defaults to has_change_permission.
        await self._require_permission(admin_model, "has_action_permission", current_user_id)

        if action not in admin_model.actions:
            raise AdminApiException(422, detail=f"{action} action is not in actions setting.")

        action_function = getattr(admin_model, action, None)
        if not action_function or not hasattr(action_function, "is_action"):
            raise AdminApiException(422, detail=f"{action} action is not registered.")

        if inspect.iscoroutinefunction(action_function):
            action_function_fn = action_function
        else:
            action_function_fn = sync_to_async(action_function)

        return await action_function_fn(payload.ids)

    async def widget_action(
        self,
        session_id: str | None,
        model: str,
        widget_action: str,
        payload: WidgetActionInputSchema,
        request: Any | None = None,
    ) -> WidgetActionResponseSchema:
        _current_user_id, current_user = await self._get_authenticated_user(session_id)

        admin_model = get_admin_or_admin_inline_model(model)
        if not admin_model:
            raise AdminApiException(404, detail=f"{model} model is not registered.")
        self._bind_admin_context(admin_model, request=request, user=current_user)

        if widget_action not in admin_model.widget_actions:
            raise AdminApiException(422, detail=f"{widget_action} action is not in widget_actions setting.")

        widget_action_function = getattr(admin_model, widget_action, None)
        if not widget_action_function or not hasattr(widget_action_function, "is_widget_action"):
            raise AdminApiException(422, detail=f"{widget_action} action is not registered.")

        if inspect.iscoroutinefunction(widget_action_function):
            widget_action_function_fn = widget_action_function
        else:
            widget_action_function_fn = sync_to_async(widget_action_function)

        return await widget_action_function_fn(payload)

    async def get_configuration(
        self,
        session_id: str | None,
        request: Any | None = None,
    ) -> ConfigurationSchema:
        try:
            current_user_id, current_user = await self._get_authenticated_user(session_id)
        except AdminApiException:
            return ConfigurationSchema(
                site_name=settings.ADMIN_SITE_NAME,
                site_sign_in_logo=settings.ADMIN_SITE_SIGN_IN_LOGO,
                site_header_logo=settings.ADMIN_SITE_HEADER_LOGO,
                site_favicon=settings.ADMIN_SITE_FAVICON,
                primary_color=settings.ADMIN_PRIMARY_COLOR,
                language=settings.ADMIN_LANGUAGE or None,
                username_field=settings.ADMIN_USER_MODEL_USERNAME_FIELD,
                date_format=settings.ADMIN_DATE_FORMAT,
                datetime_format=settings.ADMIN_DATETIME_FORMAT,
                models=[],
            )

        admin_models = cast(dict[Any, ModelAdmin | InlineModelAdmin], get_admin_models())
        models = cast(
            Sequence[ModelSchema],
            await generate_models_schema(admin_models, user_id=current_user_id, user=current_user, request=request),
        )
        return ConfigurationSchema(
            site_name=settings.ADMIN_SITE_NAME,
            site_sign_in_logo=settings.ADMIN_SITE_SIGN_IN_LOGO,
            site_header_logo=settings.ADMIN_SITE_HEADER_LOGO,
            site_favicon=settings.ADMIN_SITE_FAVICON,
            primary_color=settings.ADMIN_PRIMARY_COLOR,
            language=settings.ADMIN_LANGUAGE or None,
            username_field=settings.ADMIN_USER_MODEL_USERNAME_FIELD,
            date_format=settings.ADMIN_DATE_FORMAT,
            datetime_format=settings.ADMIN_DATETIME_FORMAT,
            models=models,
        )  # type: ignore [call-arg]
