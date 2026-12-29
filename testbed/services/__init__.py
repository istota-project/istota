"""What a stack fixture needs from anything the daemon talks to.

A **service** is anything the daemon talks to that is not the daemon. Real
(Nextcloud, a mail server) or written by us (the forge, the model endpoint).
One protocol covers both, because the fixture's job — start it, point the
rendered config at it, reset it between tests, stop it — is the same either way.

A **stub** is a service we wrote, and it is a liability to be minimized rather
than a design goal: where a real implementation can be run in a container for
comparable cost, run the real one. `HttpStub` is the shared base for the ones
that stay.

Call recording is deliberately **not** on the protocol. It is on `HttpStub`,
because it does not generalize — a mail server speaks IMAP and a real Nextcloud
is asserted through its own API, so a `calls` list on the protocol would mean
something different for two of six members. A protocol that admits the
difference beats one that pretends there is none.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol, runtime_checkable
from urllib.parse import parse_qs


@dataclass(frozen=True)
class ServiceCall:
    """One request a service was asked to serve.

    `auth` is a *shape* string rather than the credential itself — scheme and
    length, never the value. The forge stub established that rule and it is
    right for every service: an assertion needs to know a credential of the
    right kind arrived, and a fixture that stores real-looking tokens in a list
    that gets printed into failure output is a liability on a public repo.

    `auth` is not the only field that can carry a secret, though, and the other
    three are kept whole because assertions need them: GitLab REST accepts
    `?private_token=`, a live write verb can put one in a body, and `headers` is
    the raw header block. So the guarantee is about *rendering* rather than
    about storage — see `__repr__`.
    """

    method: str
    path: str
    """Query-stripped. The query string is parsed into `query`."""
    auth: str = ""
    account: str = ""
    """Whose credential it was, by the name the service knows it under."""
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    query: dict = field(default_factory=dict)

    def payload(self) -> dict:
        """`body` as a dict, whichever encoding the client happened to pick.

        JSON first, then form-encoding, because a REST client uses both — glab
        posts form bodies for some verbs and JSON for others, and an assertion
        should not have to know which. A body that is neither comes back under
        `_body` rather than raising, so a stub handler cannot die on a
        malformed request in a thread whose `handle_error` is silent.
        """
        if not self.body:
            return {}
        try:
            parsed = json.loads(self.body)
        except ValueError:
            decoded = self.body.decode("utf-8", "replace")
            return {key: value[0] for key, value in parse_qs(decoded).items()}
        return parsed if isinstance(parsed, dict) else {"_body": parsed}

    def __str__(self) -> str:  # pragma: no cover - diagnostic
        account = f" account={self.account}" if self.account else ""
        return f"{self.method} {self.path} auth={self.auth}{account}"

    # `repr`, not just `str`. pytest's assertion rewriting renders the *repr* of
    # whatever a failing comparison touched, so a dataclass's generated one is
    # what reaches the report and the terminal — and it prints `body`, `query`
    # and `headers` in full. Under a `--live` run that is a real token in a repo
    # whose pre-commit hook exists because pasted terminal output is where
    # credentials land. `assert not stub.calls_matching(...)` fails on a *list*,
    # and a list's repr calls `repr` on each element, so a `__str__`-only
    # override would be bypassed by every real failure this protects.
    __repr__ = __str__


@runtime_checkable
class Service(Protocol):
    """What the stack fixture needs from any external service."""

    name: str
    """Registry key: "gitlab", "gitlab-http", "ntfy", "feeds", "tls", "mail", "forgejo", "model", "nextcloud"."""

    @property
    def container_url(self) -> str:
        """The address a process inside the istota container reaches this on.

        For a host-side stub, `host.docker.internal` and the bound port. For a
        service running as a compose service in the same project, its service
        name. The caller never learns which.
        """

    def config(self) -> dict:
        """The `config.toml` fragment that points the daemon at this service.

        Merged over the stack's base config, on both shapes, by
        `stack.assemble_config`. Two services setting the same key is refused.
        A service the daemon reaches through seeded rows or a secrets-store
        entry returns nothing, and says so in its own override.
        """

    def reset(self) -> None:
        """Return to the state a fresh test expects.

        Clear recorded calls, restore seeded state. Called between tests against
        a session-scoped stack, so it must be cheap and total: a `reset` that
        leaves one mutation behind is a cross-test dependency that will be
        diagnosed as flake.
        """

    def close(self) -> None:
        """Stop serving and release resources. Idempotent."""


def _model_service(*args, **kwargs) -> Service:
    """Imported late, because `httpstub` imports this module.

    `services/__init__` holds `ServiceCall`, which `httpstub` needs, which every
    stub subclasses — so a top-level `from . import model_endpoint` here would
    close the cycle at import time.
    """
    from . import model_endpoint

    return model_endpoint.serve_script(*args, **kwargs)


def _gitlab_service(*args, **kwargs) -> Service:
    from . import gitlab

    return gitlab.serve(*args, **kwargs)


def _gitlab_http_service(*args, **kwargs) -> Service:
    """The forge on plain http, under a name of its own."""
    from . import gitlab

    stub = gitlab.serve(*args, **kwargs)
    stub.name = "gitlab-http"
    return stub


def _nextcloud_service(*args, **kwargs) -> Service:
    from . import nextcloud

    return nextcloud.attach(*args, **kwargs)


def _mail_service(*args, **kwargs) -> Service:
    from . import mail

    return mail.serve(*args, **kwargs)


def _forgejo_service(*args, **kwargs) -> Service:
    from . import forgejo

    return forgejo.serve(*args, **kwargs)


def _ntfy_service(*args, **kwargs) -> Service:
    from . import ntfy

    return ntfy.serve(*args, **kwargs)


def _feeds_service(*args, **kwargs) -> Service:
    from . import feeds

    return feeds.serve(*args, **kwargs)


def _tls_service(*args, **kwargs) -> Service:
    from . import tls_target

    return tls_target.serve(*args, **kwargs)


def _signaling_service(*args, **kwargs) -> Service:
    from . import signaling

    return signaling.serve(*args, **kwargs)


#: Profile service names to the factory that produces one. A profile names
#: services by string, so a typo is a `KeyError` at fixture setup rather than an
#: import error; `tests/test_testbed_services.py` closes that by checking every
#: profile's names against these keys in the default suite.
REGISTRY: dict[str, Callable[..., Service]] = {
    "model": _model_service,
    "gitlab": _gitlab_service,
    "gitlab-http": _gitlab_http_service,
    "nextcloud": _nextcloud_service,
    "mail": _mail_service,
    "forgejo": _forgejo_service,
    "ntfy": _ntfy_service,
    "feeds": _feeds_service,
    "tls": _tls_service,
    "signaling": _signaling_service,
}

#: Registry names that open a listening socket in the pytest process.
#:
#: The distinction is not cosmetic — it is exactly the set the credential rule
#: applies to. `HttpStub.start` refuses a non-loopback bind with no credential
#: because the tier binds all interfaces so a container can reach it, which on a
#: laptop on a shared network is an unauthenticated listener. A service that
#: binds nothing has no such hazard and no credential to publish, so a guard
#: iterating `REGISTRY` and demanding one of every member would be asserting
#: something false about half of it.
HOST_STUBS = frozenset({"model", "gitlab", "gitlab-http", "ntfy", "feeds", "tls"})

#: Registry names that attach to something a compose file already runs.
#:
#: All are real servers we control rather than ones we wrote, which is the
#: distinction this package draws between a service and a stub. `nextcloud` is
#: declared by the fixture overlay (`compose/nextcloud.yml`); `mail` and
#: `forgejo` are added by the profile's own overlay. None of them opens a socket
#: in the pytest process, so none has a credential to publish and the credential rule does not reach them.
#: `signaling` is here rather than in `HOST_STUBS` because the compose files
#: run it: `docker-compose.yml` declares it behind the `signaling` profile, so
#: on either shape this object configures a container and then attaches to it. It opens no socket of its
#: own, which is why the credential rule does not reach it — the secrets it
#: generates are the *server's*, published into the compose env-file rather
#: than expected by a listener in this process.
ATTACHED = frozenset({"nextcloud", "mail", "forgejo", "signaling"})


def build(name: str, *, scratch: Path, host: str, credentials=None) -> Service:
    """Construct one registered service the way a *stack* needs it.

    A separate function rather than a uniform `REGISTRY` signature, because the
    factories deliberately keep their own. `serve_script(turns, ...)` and
    `gitlab.serve(repo_root, ...)` are the API a unit test and an external
    driver use, and — the part that would be lost — they are what
    `tests/test_testbed_services.py` drives when it proves every registered
    service refuses a public bind with no credential. Flattening them into one
    "give me a service" signature that always supplies a credential would make
    that guard unwritable.

    So this is the adapter: the three things a pool has (a scratch directory,
    the interface to bind, and — on the full shape — this session's generated
    credentials) turned into what each service's own factory takes, including
    the credential each one publishes. It is an explicit branch per service
    rather than a table of partials, because each branch has something to say —
    the forge needs its repository seeded before a scenario can clone it, and a
    table would have hidden that in a lambda.

    `credentials` is a `stack.FullCredentials` and is `None` on the lean shape,
    which generates nothing. Only `nextcloud` reads it, and it *requires* it:
    that service is the one member of the registry that cannot exist without a
    running full stack to attach to.
    """
    if name not in REGISTRY:
        raise KeyError(
            f"no service named {name!r}; the registry holds {sorted(REGISTRY)}"
        )

    if name == "model":
        from . import model_endpoint

        # No turns: `Stack.reset` installs the real script before each test,
        # and a service constructed with one would let a poller's task consume
        # it in the window before the first reset.
        return model_endpoint.serve_script(
            [], host=host, credential=model_endpoint.ENDPOINT_CREDENTIAL
        )

    if name in ("gitlab", "gitlab-http"):
        from . import gitlab

        tls = {"cert_dir": scratch / "gitlab-tls"} if name == "gitlab" else {}
        stub = REGISTRY[name](
            scratch / name, host=host, token=gitlab.FORGE_TOKEN, **tls
        )
        # Seeded here rather than by the caller: a forge with no repository is
        # not a thing any scenario in this tier can use, and `reset()` rebuilds
        # exactly what `seed_repo` registered — so a stack whose repo was
        # seeded by the test would lose it at the first reset.
        #
        # Guarded, because `serve` has already bound a socket and started a
        # thread by the time `seed_repo` shells out to git. Letting that raise
        # unguarded returns nothing to the caller, so nothing has a handle to
        # close — a publicly-bound listener and a live thread for the rest of
        # the session. The pool's own cleanup cannot cover this: it only holds
        # what `build` returned.
        try:
            stub.seed_repo(stub.project)
        except BaseException:
            stub.close()
            raise
        return stub

    if name == "ntfy":
        from . import ntfy

        # The token is the service's own, and it is *checked* — see `serve`.
        # The fixture reads it back off the service and seeds the same value
        # into the container's secrets store, so the two cannot drift.
        return ntfy.serve(host=host, credential=ntfy.NTFY_TOKEN)

    if name == "feeds":
        from . import feeds

        # Nothing is registered here. A feed document is per-scenario — the
        # test adds it and seeds the matching row — and `reset()` clears the
        # registry between tests for the same reason `GitLabService.reset`
        # rebuilds its repositories rather than clearing them: a stack whose
        # documents were added at boot would lose them at the first reset.
        return feeds.serve(host=host, credential=feeds.FEEDS_CREDENTIAL)

    if name == "tls":
        from . import tls_target

        return tls_target.serve(
            scratch / "tls", host=host, credential=tls_target.TLS_TARGET_CREDENTIAL
        )

    if name == "signaling":
        from . import signaling

        # Starts nothing, like `mail`: the compose profile runs the container
        # inside the project, where the daemon reaches it by service name. What
        # this produces is the set of per-session secrets that container is
        # configured from, so nothing credential-shaped is committed and the
        # image's published defaults never stand.
        return signaling.serve()

    if name == "mail":
        from . import mail

        # Starts nothing: the profile's mail overlay runs the container inside
        # the compose project, where the daemon reaches it as `mail` on the
        # standard ports — which is what keeps istota's port-based TLS branch
        # under test. What this produces is the certificate that overlay binds
        # and the variables that point the shipped generator at the server.
        return mail.serve(scratch / "mail")

    if name == "forgejo":
        from . import forgejo

        # Starts nothing, like `mail`. The accounts and the project need a
        # running server, so `bind_stack` makes them.
        return forgejo.serve(scratch / "forgejo")

    if name == "nextcloud":
        from . import nextcloud

        if credentials is None:
            raise ValueError(
                "the nextcloud service attaches to a running full stack, so it "
                "needs that stack's generated credentials; the lean shape has "
                "none and cannot run this service"
            )
        # `localhost:<NC_PORT>`, which is nginx. Not `http://nextcloud`: that
        # name resolves only inside the compose network, and this object runs in
        # the pytest process. `container_url` is the other half of the pair.
        return nextcloud.attach(
            base_url=f"http://localhost:{credentials.nc_port}",
            admin_password=credentials.admin_password,
            bot_password=credentials.bot_password,
            test_password=credentials.user_password,
        )

    raise KeyError(  # pragma: no cover - unreachable while the two agree
        f"{name!r} is registered but `build` does not know how to construct it"
    )
