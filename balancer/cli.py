import os
import sys

import click
import httpx

from balancer.updater import UpdateError, update_installation


for _stream in (sys.stdout, sys.stderr):  # redirected Windows output may lack Polish letters
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(errors="replace")


def _base_url() -> str:
    return os.environ.get("A2A_LINK_BALANCER_URL", "http://127.0.0.1:8000")


def _client() -> httpx.Client:
    return httpx.Client(base_url=_base_url(), timeout=10)


@click.group()
def main():
    """agentctl — sterowanie balancerem A2A_Link."""


@main.command("start")
def start():
    """Uruchom A2A Link w tle i pokaż adres."""
    from balancer.starter import StartError, start_server
    address = _base_url().rstrip("/")
    try:
        started = start_server(address)
    except (StartError, ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"A2A Link: {'started' if started else 'already running'} at {address}/")


@main.command("add-project")
@click.argument("folder", type=click.Path(exists=True, file_okay=False))
@click.option("--name", default=None, help="Nazwa w panelu; domyślnie nazwa folderu.")
def add_project(folder, name):
    """Dodaj repozytorium Git do listy projektów w panelu."""
    from balancer import settings
    try:
        added = settings.add_project(folder, name)
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Projekt {added} jest na liście. Odśwież stronę panelu.")


@main.command()
def status():
    """Tabela zadań."""
    with _client() as c:
        tasks = c.get("/tasks").raise_for_status().json()
    click.echo(f"{'id':<14}{'status':<14}{'agent':<10}description")
    for t in tasks:
        click.echo(f"{t['id']:<14}{t['status']:<14}{(t['agent'] or '-'):<10}{t['description']}")


@main.command("add-task")
@click.option("--description", required=True)
@click.option("--model-hint", default="")
@click.option("--capability", default=None)
def add_task(description, model_hint, capability):
    """Dodaj zadanie; wypisuje id."""
    with _client() as c:
        r = c.post("/tasks", json={"description": description, "model_hint": model_hint,
                                   "required_capability": capability}).raise_for_status()
    click.echo(r.json()["id"])


@main.command()
def issues():
    """Zadania needs_human + incydenty."""
    with _client() as c:
        tasks = c.get("/tasks", params={"status": "needs_human"}).raise_for_status().json()
        incidents = c.get("/incidents").raise_for_status().json()
    for t in tasks:
        click.echo(f"needs_human {t['id']}: {t['description']} — {t['error']}")
    for i in incidents:
        click.echo(f"incident #{i['id']} [{i['agent']}] {i['kind']}: {i['detail']}")


def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


@main.command("approve-test")
@click.argument("proposal", required=False)
def approve_test(proposal):
    """Zatwierdź test zaproponowany przez agenta (bez argumentu: pokaż oczekujące)."""
    from mcp_server.project_tests import TestStore, start_runs
    store = TestStore()
    pending = store.pending()
    if proposal is None:
        for key, raw in pending.items():
            click.echo(f"{key}: {raw['project']} / {raw['name']}: {raw['command']}")
        if not pending:
            click.echo("Brak oczekujących testów.")
        return
    if not _interactive():  # an agent could otherwise pipe its own answer
        raise click.ClickException("Zatwierdzanie wymaga interaktywnego terminala.")
    raw = pending.get(proposal)
    if raw is None:
        raise click.ClickException(f"Nie ma oczekującego testu {proposal}")
    click.echo(f"Projekt: {raw['project']}\nTest: {raw['name']}\nPolecenie: {raw['command']}\n"
               f"Folder: {raw['directory'] or '(główny)'}\nLimit czasu: {raw['timeout_s']} s"
               + (f"\nDołączone pliki: {', '.join(raw['include'])}" if raw.get("include") else ""))
    if click.confirm("Zatwierdzić?"):
        runs = store.approve(proposal)
        start_runs(runs)
        click.echo("Zatwierdzono. Test rusza." if runs else "Zatwierdzono.")
    else:
        store.reject(proposal)
        click.echo("Odrzucono.")


@main.command("wait-tests")
@click.argument("request_id")
def wait_tests(request_id):
    """Czekaj na koniec testów i pokaż wynik (kod 0: przeszły, 1: nie, 2: brak wyniku)."""
    import json
    from mcp_server.issue_service import IssueService
    from mcp_server.project_tests import wait_for_result
    out = wait_for_result(IssueService(_base_url()), request_id)
    click.echo(json.dumps(out, ensure_ascii=False, indent=2))
    sys.exit({"succeeded": 0, "error": 2}.get(out["status"], 1))


@main.command("stop")
def stop():
    """Zakończ proces A2A Link, także gdy się zawiesił."""
    from balancer.stopper import StopError, stop_server
    try:
        how = stop_server(_base_url())
    except StopError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"A2A Link: {how}." if how else "A2A Link: not found (not running).")


@main.command("update")
def update():
    """Pobierz aktualizację z oficjalnego GitHuba i zainstaluj ją w tym środowisku."""
    try:
        result = update_installation()
    except UpdateError as exc:
        raise click.ClickException(str(exc)) from exc

    if result["status"] == "up_to_date":
        click.echo(f"A2A-Link {result['to_version']} is already up to date.")
        return
    click.echo(f"Updated A2A-Link {result['from_version']} → {result['to_version']}.")
    click.echo("Restart the balancer, runner, and MCP clients to load the update.")


if __name__ == "__main__":
    main()
