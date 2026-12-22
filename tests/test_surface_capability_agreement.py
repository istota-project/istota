"""The leaf and the transports declare the same room facts.

Two places state what role a surface plays in the room model, deliberately.
`TransportCapabilities` carries `room_view`, `inbound_room_role` and
`user_turn_mirror` because somebody adding a surface is looking at the transport
class, and `istota.rooms.surfaces` carries the same three because the readers that ask
the question — `web_app._user_row_display` in the web process, the scheduler's
two gates — have no `Config` and no instantiated transport to read them from,
and must not get a different answer on a deployment where the surface is
switched off.

Duplication with a test holding it in step is the trade the spec chose over an
indirection at the declaration site, and it is the arrangement
`sandbox_cache_sweeper` already uses against `executor`'s cache directory names
and `usage/render.py` against `usageFormat.ts`. This file is the other half of
that trade: without it the two copies drift and the leaf is a guess.
"""

import pytest

from istota.rooms import surfaces
from istota.config import Config
from istota.transport import make_registry
from istota.transport._types import TransportCapabilities
from istota.transport.registry import PERSON_SOURCE_TYPES

# Every surface name a registry can produce. Restated rather than derived from
# `surfaces.SURFACES`, so dropping a row from the leaf shortens the enumeration
# instead of failing it — the coverage test below is what holds this list and
# the leaf equal, and it is the one that goes red when a surface is added.
EVERY_SURFACE = (
    "email", "istota_file", "ntfy", "repl", "sms", "talk", "web", "whatsapp",
)


@pytest.fixture(scope="module")
def transports():
    """Every transport, instantiated with each config-gated surface enabled."""
    config = Config()
    config.talk.enabled = True
    config.email.enabled = True
    config.sms.enabled = True
    config.whatsapp.enabled = True
    registry = make_registry(config)
    return {name: registry.get(name) for name in registry.names()}


class TestTheTwoDeclarationsAgree:
    @pytest.mark.parametrize("name", EVERY_SURFACE)
    def test_room_view_agrees(self, transports, name):
        assert transports[name].capabilities.room_view == surfaces.room_view(name)

    @pytest.mark.parametrize("name", EVERY_SURFACE)
    def test_inbound_room_role_agrees(self, transports, name):
        # The leaf spells this one `room_role`: it has no outbound half to
        # distinguish it from, where the capability record sits beside
        # `room_view` and needs the direction saying.
        assert (
            transports[name].capabilities.inbound_room_role
            == surfaces.room_role(name)
        )

    @pytest.mark.parametrize("name", EVERY_SURFACE)
    def test_user_turn_mirror_agrees(self, transports, name):
        assert (
            transports[name].capabilities.user_turn_mirror
            == surfaces.user_turn_mirror(name)
        )

    def test_the_enumeration_covers_the_registry_and_the_leaf(self, transports):
        # Vacuity guard for the three tests above: each is parametrized over a
        # hand list, so a surface missing from it is checked by nothing. The
        # equality is stated in both directions because the two failures read
        # differently — a name here with no transport is a stale list, a
        # transport with no name here is an unchecked surface.
        assert set(EVERY_SURFACE) == set(transports)
        assert set(EVERY_SURFACE) == set(surfaces.SURFACES)


class TestWhatAPersonWritesFrom:
    def test_it_is_every_transport_that_takes_a_turn_and_the_cli(self, transports):
        """#1409: `!status` kept a list of its own that no new surface reached.
        `ntfy` only sends; the CLI has no transport."""
        assert PERSON_SOURCE_TYPES == (set(transports) - {"ntfy"}) | {"cli"}

    def test_every_reader_of_the_question_has_the_one_list(self):
        from istota import commands
        from istota.memory import sleep_cycle
        from istota.webui import app as web_app

        assert commands.PERSON_SOURCE_TYPES is PERSON_SOURCE_TYPES
        assert sleep_cycle.INTERACTIVE_SOURCE_TYPES is PERSON_SOURCE_TYPES
        assert web_app._INTERACTIVE_SOURCES is PERSON_SOURCE_TYPES


class TestTheCapabilityRecordIsInternallyConsistent:
    def test_a_mirror_mode_is_only_declared_on_an_external_room_view(
        self, transports,
    ):
        # `user_turn_mirror` is a refinement of `room_view == "external"`, not
        # an independent axis: a surface that is not an external room view is
        # never a fan-out target, so a mirror mode declared there names
        # behaviour no path can perform. The leaf asserts the same thing over
        # its own table (`test_surface_facts.py`); the two records are what
        # would disagree.
        #
        # Deliberately one-way. The reverse — an external room view must
        # declare a mirror mode — would refuse a declaration the model permits:
        # `None` is a legal answer to "how does this surface show a turn it did
        # not receive natively", and a third external view that genuinely
        # carries none would have to lie to get past it. What covers the
        # forget-to-declare case instead is the pair of properties below it:
        # `SurfaceRoomFacts` takes no defaults, so the leaf author must state an
        # answer, and the agreement tests above then require the transport to
        # match it. Both halves have to be forgotten together, and only one of
        # them can be.
        for name, transport in transports.items():
            caps = transport.capabilities
            if caps.user_turn_mirror is not None:
                assert caps.room_view == "external", name

    def test_a_room_view_is_declared_by_a_room_member(self, transports):
        # True of every surface today and not a law — `is_room_member` and
        # `is_room_view` are separate questions and the scheduler's confirmation
        # gate is where they could diverge. Here to make a declaration that
        # breaks it a deliberate act rather than a typo.
        for name, transport in transports.items():
            caps = transport.capabilities
            if caps.room_view is not None:
                assert caps.inbound_room_role == "member", name


def test_assurance_has_one_copy():
    # Unlike the three room facts, assurance is not restated on the transport:
    # `rooms.surfaces.SURFACES` is its only declaration, so there is nothing
    # for an agreement test to hold in step.
    import dataclasses

    names = {f.name for f in dataclasses.fields(TransportCapabilities)}
    assert "assurance" not in names
    assert all(hasattr(facts, "assurance") for facts in surfaces.SURFACES.values())


class TestTheDefaults:
    def test_an_undeclared_surface_is_no_part_of_the_room_model(self):
        # `ntfy`, `istota_file` and `repl` declare none of the three and rely on
        # these defaults, which is why they are asserted rather than assumed.
        # The conservative answer is also the safe one at every site the leaf
        # feeds: an unrecognised surface neither owns a room nor shows one.
        caps = TransportCapabilities()
        assert caps.room_view is None
        assert caps.inbound_room_role is None
        assert caps.user_turn_mirror is None

    @pytest.mark.parametrize("name", ["ntfy", "istota_file", "repl"])
    def test_the_non_room_surfaces_declare_nothing(self, transports, name):
        caps = transports[name].capabilities
        assert (caps.room_view, caps.inbound_room_role, caps.user_turn_mirror) == (
            None, None, None,
        )


@pytest.mark.parametrize("name", ["sms", "whatsapp"])
def test_phone_transports_declare_membership_without_a_room_view(transports, name):
    caps = transports[name].capabilities
    assert (caps.inbound_room_role, caps.room_view, caps.user_turn_mirror) == (
        "member", None, None,
    )
