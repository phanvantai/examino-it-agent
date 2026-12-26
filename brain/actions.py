#!/usr/bin/env python3
"""Examino IT Agent — help desk action executor.

Runs ON the mini PC next to the bot, because the Examino credentials
(.secrets/centers.env) live there and never leave it. The tier-1 brain
(classify.py, on the Muse VM) invokes this over SSH only AFTER the
requester has confirmed the action in the group chat (safe actions) or
Tai has approved it (sensitive actions).

Usage:
  actions.py --center <slug>          # JSON spec on stdin
  {"op": "invite_student", "params": {"name": "...", "email": "..."}}

Ops (v1 — mirror each center's allowedActions in config/centers.json):
  invite_student        params: name, email
  invite_teacher        params: name, email
  create_student_in_class
                        params: name, className | classId, email (optional)
                        — for students WITHOUT an email: creates the
                        account directly and places it into a class;
                        the student logs in with a student code.
  create_student        params: name, email (optional)
                        — directory student, name only (POST /api/students,
                        Examino v0.31.483+): no invitation, no placement,
                        no billing; logs in with a student code.
  update_member         params: newName + (memberId | targetName)
  reset_password        params: name
                        — sends the password-reset email to the
                        member's account email (public Examino API;
                        the API always answers generically, so the
                        result only proves the request was accepted,
                        not that SMTP delivered it).
  invite_staff          params: name, email, roles | copyRolesFrom
                        — invites a STAFF account with the given
                        staff roles, or copies them from an existing
                        member (separate personal-email account for
                        the same person, Tai 2026-12-26).
  find_member           params: name            (read-only helper)

Verification (Tai, 2026-12-26): an API success response is not
proof. Every mutating op re-reads the member list afterwards and
only reports ok when the record is really there with the expected
email/roles/name; invite ops also check the email delivery status
the API returns ("sent" = SMTP accepted it). Results carry
"verified" details and "fullyVerified"; a partial result (account
created, email not delivered) is reported as such so the group
message never claims more than was checked. reset_password cannot
verify delivery (the public API answers generically by design), so
it verifies the member and that the center's SMTP is configured
before sending, and says so in "verified".

Successful results carry a "viewUrl" (the record's page in the center's
Examino workspace) so the bot can link straight to it. The invite
acceptance URL/token from the invite response is NEVER propagated —
it is a credential for the invitee only.

Output: one JSON object on stdout, {"ok": true, ...} on success or
{"ok": false, "error": "..."} on failure; exit code mirrors "ok".
Credentials and tokens are never printed.
"""
import argparse
import configparser
import http.cookiejar
import json
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REGISTRY_PATH = ROOT / "config" / "centers.json"
SECRETS_PATH = ROOT / ".secrets" / "centers.env"


def fail(error, **extra):
    print(json.dumps({"ok": False, "error": error, **extra}, ensure_ascii=False))
    sys.exit(1)


def normalize(text):
    """Lowercase + strip Vietnamese diacritics, for fuzzy name matching."""
    decomposed = unicodedata.normalize("NFD", text or "")
    stripped = "".join(c for c in decomposed if unicodedata.category(c) != "Mn")
    return " ".join(stripped.lower().replace("đ", "d").split())


class ExaminoClient:
    def __init__(self, base_url, email, password):
        self.base = base_url.rstrip("/")
        self.email = email
        self.password = password
        jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar)
        )

    def _call(self, method, path, form=None, payload=None):
        data = None
        headers = {}
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
        elif payload is not None:
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method
        )
        try:
            with self.opener.open(request, timeout=30) as response:
                body = response.read().decode("utf-8", "replace")
                try:
                    return response.status, json.loads(body) if body.strip() else {}
                except json.JSONDecodeError:
                    # e.g. the Auth.js callback answers with a redirect page;
                    # callers verify results through the session endpoint.
                    return response.status, {}
        except urllib.error.HTTPError as error:
            body = error.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(body)
            except json.JSONDecodeError:
                parsed = {}
            message = parsed.get("error") or f"HTTP {error.code}"
            raise RuntimeError(message) from error

    def login(self):
        _, csrf = self._call("GET", "/api/auth/csrf")
        self._call("POST", "/api/auth/callback/credentials", form={
            "csrfToken": csrf["csrfToken"],
            "loginInput": self.email,
            "password": self.password,
            "json": "true",
        })
        _, session = self._call("GET", "/api/auth/session")
        if not session or not session.get("user"):
            raise RuntimeError("login failed (no session)")

    def list_members(self):
        members, page = [], 1
        while True:
            _, data = self._call("GET", f"/api/members?page={page}&pageSize=100")
            members.extend(data.get("data", []))
            if page >= data.get("totalPages", 1):
                return members
            page += 1

    def find_member(self, name):
        query = normalize(name)
        matches = []
        for member in self.list_members():
            candidate = normalize(member.get("name"))
            if query and (query in candidate or candidate in query):
                matches.append({
                    "id": member.get("id"),
                    "name": member.get("name"),
                    "email": member.get("email"),
                    "accountType": member.get("accountType"),
                    "status": member.get("status"),
                    "roles": member.get("assignedStaffRoles") or [],
                })
        return matches

    def invite(self, name, email, account_type, roles=None):
        payload = {"name": name, "email": email, "accountType": account_type}
        if account_type == "STAFF":
            payload["staffRoles"] = roles or ["TEACHER"]
        else:
            payload["staffRoles"] = []
        status, result = self._call("POST", "/api/members/invite", payload=payload)
        return status, result

    def unique_member(self, name):
        matches = self.find_member(name or "")
        if not matches:
            fail("member not found", name=name)
        if len(matches) > 1:
            fail("ambiguous member name", candidates=matches)
        return matches[0]

    def reset_password(self, name):
        member = self.unique_member(name)
        if not member.get("email"):
            fail("member has no email", name=member.get("name"))
        email_state = self.email_configured()
        if not email_state["configured"]:
            fail("center email (SMTP) is not configured; "
                 "reset email would not be delivered",
                 emailConfigured=False)
        status, _ = self._call(
            "POST", "/api/auth/password-reset/request",
            payload={"email": member["email"]},
        )
        return status, member, email_state

    def email_configured(self):
        """Is the center's SMTP enabled and complete? Read-only;
        never returns credentials."""
        try:
            _, data = self._call(
                "GET", "/api/notifications/channels/email/settings")
        except RuntimeError:
            return {"configured": False, "enabled": False}
        configured = bool(
            data.get("enabled") and data.get("host")
            and data.get("fromEmail") and data.get("passwordConfigured")
        )
        return {"configured": configured,
                "enabled": bool(data.get("enabled"))}

    def member_by_id(self, member_id):
        for member in self.list_members():
            if str(member.get("id")) == str(member_id):
                return member
        return None

    def verify_invite(self, member_id, email, account_type, roles=None):
        """Re-read the member list: the invited account must really
        exist with the expected email, type and staff roles."""
        found = self.member_by_id(member_id) if member_id else None
        checks = {
            "member": found is not None,
            "email": bool(found) and (found.get("email") or "").lower()
                     == (email or "").lower(),
            "accountType": bool(found)
                           and found.get("accountType") == account_type,
        }
        if roles:
            checks["roles"] = bool(found) and set(roles) <= set(
                found.get("assignedStaffRoles") or [])
        return found, checks

    def list_classes(self):
        _, data = self._call("GET", "/api/classroom/classes")
        return data if isinstance(data, list) else data.get("data", [])

    def find_class(self, name):
        query = normalize(name)
        matches = []
        for klass in self.list_classes():
            candidate = normalize(klass.get("name"))
            if query and (query in candidate or candidate in query):
                matches.append({
                    "id": klass.get("id"),
                    "name": klass.get("name"),
                    "status": klass.get("status"),
                })
        return matches

    def create_student_in_class(self, class_id, name, email=None):
        payload = {
            "name": name,
            "email": email or None,
            "profileValues": {},
            "sendInvitation": bool(email),
        }
        status, result = self._call(
            "POST", f"/api/classroom/classes/{class_id}/students/new",
            payload=payload,
        )
        return status, result

    def create_student(self, name, email=None):
        payload = {"name": name, "email": email or None, "profileValues": {}}
        status, result = self._call("POST", "/api/students", payload=payload)
        return status, result

    def view_url(self, account_type, user_id):
        if not user_id:
            return None
        section = "staff" if account_type == "STAFF" else "students"
        return f"{self.base}/workspace/{section}/{user_id}"

    def rename_member(self, member_id, new_name):
        _, before = self._call("GET", f"/api/members/{member_id}")
        before_name = before.get("name") or (before.get("user") or {}).get("name")
        account_type = before.get("accountType") or (before.get("user") or {}).get(
            "accountType"
        )
        _, after = self._call(
            "PATCH", f"/api/members/{member_id}", payload={"name": new_name}
        )
        return before_name, after.get("name") or new_name, account_type


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--center", required=True, help="center slug")
    args = parser.parse_args()

    try:
        spec = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        fail("invalid JSON spec on stdin")
    op = spec.get("op")
    params = spec.get("params") or {}

    registry = json.loads(REGISTRY_PATH.read_text("utf-8"))
    center = next(
        (c for c in registry.get("centers", []) if c.get("slug") == args.center),
        None,
    )
    if not center:
        fail(f"unknown center: {args.center}")
    if not center.get("enabled"):
        fail(f"center disabled: {args.center}")
    if not center.get("baseUrl"):
        fail(f"center has no baseUrl: {args.center}")

    secrets = configparser.RawConfigParser()
    secrets.read(SECRETS_PATH)
    if not secrets.has_section(args.center):
        fail(f"no credentials for center: {args.center}")

    client = ExaminoClient(
        center["baseUrl"],
        secrets.get(args.center, "email"),
        secrets.get(args.center, "password"),
    )
    try:
        client.login()
        if op == "find_member":
            print(json.dumps(
                {"ok": True, "matches": client.find_member(params.get("name", ""))},
                ensure_ascii=False,
            ))
        elif op == "reset_password":
            if not params.get("name"):
                fail("reset_password needs params.name")
            status, member, email_state = client.reset_password(
                params["name"])
            print(json.dumps({
                "ok": True,
                "status": status,
                "verified": {
                    "member": True,
                    "emailConfigured": email_state["configured"],
                    "emailDelivery": "unverifiable-generic-api",
                },
                "fullyVerified": False,
                "memberId": member.get("id"),
                "name": member.get("name"),
                "email": member.get("email"),
                "accountType": member.get("accountType"),
                "roles": member.get("roles") or [],
                "centerName": center.get("name"),
                "viewUrl": client.view_url(
                    member.get("accountType"), member.get("id")),
            }, ensure_ascii=False))
        elif op == "invite_staff":
            name, email = params.get("name"), params.get("email")
            if not name or not email:
                fail("invite_staff needs params.name and params.email")
            roles = params.get("roles")
            if not roles and params.get("copyRolesFrom"):
                roles = client.unique_member(
                    params["copyRolesFrom"]).get("roles") or []
            if not roles:
                fail("invite_staff needs params.roles or copyRolesFrom "
                     "with existing staff roles")
            status, result = client.invite(name, email, "STAFF", roles=roles)
            member = result.get("member") or {}
            delivery = (result.get("delivery") or {}).get("status")
            found, checks = client.verify_invite(
                member.get("id"), email, "STAFF", roles=roles)
            if not all(checks.values()):
                fail("verification failed after invite_staff",
                     verified=checks, delivery=delivery,
                     memberId=member.get("id"))
            print(json.dumps({
                "ok": True,
                "status": status,
                "memberId": member.get("id"),
                "invited": {
                    "name": found.get("name") or name,
                    "email": found.get("email") or email,
                    "accountType": "STAFF",
                    "roles": found.get("assignedStaffRoles") or roles,
                    "memberStatus": found.get("status"),
                },
                "delivery": delivery,
                "verified": {**checks, "emailDelivery": delivery},
                "fullyVerified": delivery == "sent",
                "viewUrl": client.view_url("STAFF", member.get("id")),
            }, ensure_ascii=False))
        elif op in ("invite_student", "invite_teacher"):
            name, email = params.get("name"), params.get("email")
            if not name or not email:
                fail("invite needs params.name and params.email")
            account_type = "STUDENT" if op == "invite_student" else "STAFF"
            status, result = client.invite(name, email, account_type)
            member = result.get("member") or {}
            delivery = (result.get("delivery") or {}).get("status")
            roles = ["TEACHER"] if account_type == "STAFF" else None
            found, checks = client.verify_invite(
                member.get("id"), email, account_type, roles=roles)
            if not all(checks.values()):
                fail("verification failed after invite",
                     verified=checks, delivery=delivery,
                     memberId=member.get("id"))
            print(json.dumps({
                "ok": True,
                "status": status,
                "memberId": member.get("id"),
                "invited": {
                    "name": found.get("name") or name,
                    "email": found.get("email") or email,
                    "accountType": account_type,
                    "memberStatus": found.get("status"),
                },
                "delivery": delivery,
                "verified": {**checks, "emailDelivery": delivery},
                "fullyVerified": delivery == "sent",
                "viewUrl": client.view_url(account_type, member.get("id")),
            }, ensure_ascii=False))
        elif op == "create_student_in_class":
            name = params.get("name")
            if not name:
                fail("create_student_in_class needs params.name")
            class_id = params.get("classId")
            class_name = params.get("className")
            if not class_id:
                matches = client.find_class(class_name or "")
                if not matches:
                    fail("class not found", className=class_name)
                if len(matches) > 1:
                    fail("ambiguous class name", candidates=matches)
                class_id, class_name = matches[0]["id"], matches[0]["name"]
            status, result = client.create_student_in_class(
                class_id, name, params.get("email")
            )
            student_id = result.get("studentUserId")
            found = client.member_by_id(student_id) if student_id else None
            if not found:
                fail("verification failed after create_student_in_class",
                     studentUserId=student_id)
            print(json.dumps({
                "ok": True,
                "status": status,
                "verified": {"member": True},
                "fullyVerified": True,
                "studentUserId": student_id,
                "classId": class_id,
                "className": class_name,
                "invitation": result.get("invitation"),
                "viewUrl": client.view_url("STUDENT", student_id),
            }, ensure_ascii=False))
        elif op == "create_student":
            name = params.get("name")
            if not name:
                fail("create_student needs params.name")
            status, result = client.create_student(name, params.get("email"))
            student_id = result.get("studentUserId")
            found = client.member_by_id(student_id) if student_id else None
            if not found:
                fail("verification failed after create_student",
                     studentUserId=student_id)
            print(json.dumps({
                "ok": True,
                "status": status,
                "verified": {"member": True},
                "fullyVerified": True,
                "studentUserId": student_id,
                "name": found.get("name") or name,
                "email": result.get("email"),
                "studentCode": result.get("studentCode"),
                "viewUrl": client.view_url("STUDENT", student_id),
            }, ensure_ascii=False))
        elif op == "update_member":
            new_name = params.get("newName")
            if not new_name:
                fail("update_member needs params.newName")
            member_id = params.get("memberId")
            if not member_id:
                matches = client.find_member(params.get("targetName", ""))
                if not matches:
                    fail("member not found", targetName=params.get("targetName"))
                if len(matches) > 1:
                    fail("ambiguous member name", candidates=matches)
                member_id = matches[0]["id"]
            before, after, account_type = client.rename_member(member_id, new_name)
            found = client.member_by_id(member_id)
            if not found or found.get("name") != new_name:
                fail("verification failed after update_member",
                     memberId=member_id,
                     foundName=(found or {}).get("name"))
            print(json.dumps({
                "ok": True,
                "verified": {"member": True, "name": True},
                "fullyVerified": True,
                "memberId": member_id,
                "before": before,
                "after": after,
                "viewUrl": client.view_url(account_type, member_id),
            }, ensure_ascii=False))
        else:
            fail(f"unknown op: {op}")
    except RuntimeError as error:
        fail(str(error))


if __name__ == "__main__":
    main()
