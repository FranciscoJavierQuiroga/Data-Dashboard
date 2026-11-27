from __future__ import annotations

from io import BytesIO

from openpyxl import load_workbook

from app.core.config import settings


def _create_catalog(client, admin_headers):
    eps = client.post(
        f"{settings.api_v1_prefix}/catalogs/eps",
        json={"name": "EPS Flujo"},
        headers=admin_headers,
    )
    assert eps.status_code == 201, eps.text
    program = client.post(
        f"{settings.api_v1_prefix}/catalogs/programs",
        json={"name": "Dt Flujo"},
        headers=admin_headers,
    )
    assert program.status_code == 201, program.text
    indicator = client.post(
        f"{settings.api_v1_prefix}/catalogs/indicators",
        json={
            "program_id": program.json()["id"],
            "name": "INDICADOR FLUJO",
            "kind": "otro",
        },
        headers=admin_headers,
    )
    assert indicator.status_code == 201, indicator.text
    return eps.json(), program.json(), indicator.json()


def _create_eps_user(client, admin_headers, eps_id: int, email: str):
    response = client.post(
        f"{settings.api_v1_prefix}/users",
        json={
            "email": email,
            "password": "EpsPass123!",
            "full_name": "Usuario EPS",
            "role": "eps_user",
            "eps_id": eps_id,
        },
        headers=admin_headers,
    )
    assert response.status_code == 201, response.text
    assert response.json()["eps_name"] == "EPS Flujo"
    login = client.post(
        f"{settings.api_v1_prefix}/auth/login-json",
        json={"email": email, "password": "EpsPass123!"},
    )
    assert login.status_code == 200, login.text
    session = login.json()
    assert session["eps_id"] == eps_id
    return {"Authorization": f"Bearer {session['access_token']}"}


def _template_with_value(client, headers, value: float) -> bytes:
    response = client.get(
        f"{settings.api_v1_prefix}/imports/eps/template?year=2026&month=3",
        headers=headers,
    )
    assert response.status_code == 200, response.text
    workbook = load_workbook(BytesIO(response.content))
    sheet = workbook["Datos"]
    assert sheet.cell(row=1, column=1).value == "EPS"
    assert sheet.cell(row=2, column=1).value == "EPS Flujo"
    assert sheet.cell(row=2, column=2).value == "Dt Flujo"
    assert sheet.cell(row=2, column=3).value == "INDICADOR FLUJO"
    sheet.cell(row=2, column=6).value = value
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def _upload(client, headers, content: bytes):
    return client.post(
        f"{settings.api_v1_prefix}/imports/eps-monthly",
        files={
            "file": (
                "reporte_mensual_2026_03.xlsx",
                content,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        headers=headers,
    )


def test_eps_user_uploads_and_admin_approves(client, admin_headers):
    eps, _, _ = _create_catalog(client, admin_headers)
    eps_headers = _create_eps_user(client, admin_headers, eps["id"], "eps@example.com")

    content = _template_with_value(client, eps_headers, 42)
    response = _upload(client, eps_headers, content)
    assert response.status_code == 200, response.text
    batch = response.json()
    assert batch["status"] == "pending_review", batch["errors"]
    assert batch["eps_id"] == eps["id"]
    assert batch["period_year"] == 2026
    assert batch["period_month"] == 3
    assert batch["error_count"] == 0
    assert batch["quality_report"]["quality_score"] == 100

    pending = client.get(
        f"{settings.api_v1_prefix}/imports?dataset_type=eps_monthly",
        headers=eps_headers,
    )
    assert pending.status_code == 200, pending.text
    assert pending.json()["total"] == 1

    commit = client.post(
        f"{settings.api_v1_prefix}/imports/{batch['id']}/commit",
        headers=admin_headers,
    )
    assert commit.status_code == 409

    approve = client.post(
        f"{settings.api_v1_prefix}/imports/{batch['id']}/approve",
        headers=admin_headers,
    )
    assert approve.status_code == 200, approve.text
    assert approve.json()["inserted"] == 1
    assert approve.json()["batch"]["status"] == "committed"

    dashboard = client.get(f"{settings.api_v1_prefix}/dashboard")
    assert dashboard.status_code == 200
    monthly = dashboard.json()["mensual"]
    assert len(monthly) == 1
    assert monthly[0]["VALOR_MES"] == 42
    assert monthly[0]["EPS"] == "EPS Flujo"


def test_eps_scope_rejects_other_eps_and_bad_values(client, admin_headers):
    eps, _, _ = _create_catalog(client, admin_headers)
    other = client.post(
        f"{settings.api_v1_prefix}/catalogs/eps",
        json={"name": "Otra EPS"},
        headers=admin_headers,
    )
    assert other.status_code == 201
    eps_headers = _create_eps_user(client, admin_headers, eps["id"], "eps2@example.com")

    forbidden = client.get(
        f"{settings.api_v1_prefix}/imports/eps/template"
        f"?year=2026&month=3&eps_id={other.json()['id']}",
        headers=eps_headers,
    )
    assert forbidden.status_code == 403

    content = _template_with_value(client, eps_headers, -1)
    response = _upload(client, eps_headers, content)
    assert response.status_code == 200, response.text
    batch = response.json()
    assert batch["status"] == "needs_changes"
    assert batch["error_count"] >= 1

    approve = client.post(
        f"{settings.api_v1_prefix}/imports/{batch['id']}/approve",
        headers=admin_headers,
    )
    assert approve.status_code == 409

    reject = client.post(
        f"{settings.api_v1_prefix}/imports/{batch['id']}/reject",
        json={"notes": "Corrija el valor negativo"},
        headers=admin_headers,
    )
    assert reject.status_code == 200, reject.text
    assert reject.json()["status"] == "rejected"
    assert reject.json()["review_notes"] == "Corrija el valor negativo"
