from dbops_frontend.api.base import ServiceClient


class ExecutorApi(ServiceClient):
    """The only client allowed to change anything. Used by the Approvals and Users pages alone."""

    service = "executor"

    def approve(self, cr_id: str, mode: str, override_reason: str | None = None) -> dict:
        return self._post(f"/change-requests/{cr_id}/approve", {"mode": mode, "override_reason": override_reason})

    def reject(self, cr_id: str, reason: str) -> dict:
        return self._post(f"/change-requests/{cr_id}/reject", {"reason": reason})

    def withdraw(self, cr_id: str) -> dict:
        return self._post(f"/change-requests/{cr_id}/withdraw")

    def cancel(self, cr_id: str, reason: str) -> dict:
        return self._post(f"/change-requests/{cr_id}/cancel", {"reason": reason})

    def retry_cleanup(self, cr_id: str) -> dict:
        return self._post(f"/change-requests/{cr_id}/retry-cleanup")

    # ---- /admin/users (PRIVILEGED only; the executor refuses everything else) ----

    def list_users(self) -> list[dict]:
        return self._get("/admin/users")

    def create_user(self, username: str, email: str, role: str) -> dict:
        return self._post("/admin/users", {"username": username, "email": email, "role": role})

    def change_role(self, username: str, role: str) -> dict:
        return self._post(f"/admin/users/{username}/role", {"role": role})

    def disable_user(self, username: str) -> dict:
        return self._post(f"/admin/users/{username}/disable")

    def enable_user(self, username: str) -> dict:
        return self._post(f"/admin/users/{username}/enable")

    def reset_password(self, username: str) -> dict:
        return self._post(f"/admin/users/{username}/reset-password")

    def reset_mfa(self, username: str) -> dict:
        return self._post(f"/admin/users/{username}/reset-mfa")

    def resend_invite(self, username: str) -> dict:
        return self._post(f"/admin/users/{username}/resend-invite")
