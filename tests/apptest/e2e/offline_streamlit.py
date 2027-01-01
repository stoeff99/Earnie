"""``streamlit`` CLI with the Open-Meteo archive mocked, for the local e2e server.

The server is its own process, so the mock of the AppTests does not reach it. Seeding its
disk cache instead only covers the surfaces of the seeded house: every other house (the one
the journey creates) was fetched live, and CI failed whenever Open-Meteo did not answer.
"""
from __future__ import annotations

import sys

from pytest import MonkeyPatch
from streamlit.web.cli import main

from tests.fixtures.open_meteo_mock import install_open_meteo_climate_mock

if __name__ == "__main__":
    install_open_meteo_climate_mock(MonkeyPatch())  # stays for the life of the process
    sys.exit(main(prog_name="streamlit"))
