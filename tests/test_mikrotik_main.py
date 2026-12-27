"""Ciclo do coletor: o traceroute lento nao pode segurar ping, saude e envio ao Zabbix."""
import argparse
import asyncio
from contextlib import nullcontext

import pytest

import mikrotik.__main__ as principal
from mikrotik.config import RouterConfig

ARGS = argparse.Namespace(zabbix_server="z", zabbix_port=1)


@pytest.fixture
def cenario(monkeypatch):
    enviados: list[list[str]] = []
    estado = {"traceroutes": 0, "liberar": asyncio.Event(), "falhar": False}

    class Cliente:
        def __init__(self, router):
            pass

        def sessao(self):
            return nullcontext()

    class Sink:
        def __init__(self, *a):
            pass

        def send(self, metrics):
            enviados.append([m[0] for m in metrics])

    async def links(router, client, metrics):
        metrics.append(("ping", 1))
        return True

    async def saude(router, health, metrics):
        metrics.append(("saude", 1))

    async def traceroute(router, client, metrics):
        estado["traceroutes"] += 1
        if estado["falhar"]:
            raise RuntimeError("falha simulada")
        await estado["liberar"].wait()
        metrics.append(("salto", 1))

    monkeypatch.setattr(principal, "MikrotikClient", Cliente)
    monkeypatch.setattr(principal, "RouterHealthClient", Cliente)
    monkeypatch.setattr(principal, "ZabbixSink", Sink)
    monkeypatch.setattr(principal, "_collect_links", links)
    monkeypatch.setattr(principal, "_collect_health", saude)
    monkeypatch.setattr(principal, "_collect_traceroute", traceroute)
    monkeypatch.setattr(principal, "_last_traceroute_run", {})
    monkeypatch.setattr(principal, "_traceroute_tasks", {})
    return enviados, estado


def _router(intervalo: int = 3600) -> RouterConfig:
    return RouterConfig(
        unit="frigorifico", host="1.2.3.4", api_port=8729, use_ssl=True, username="u", password="p",
        branch="v7", zabbix_host="h", poll_interval=60, links=[], traceroute_interval_s=intervalo,
    )


@pytest.mark.asyncio
async def test_traceroute_lento_nao_segura_o_ciclo(cenario):
    enviados, estado = cenario
    for _ in range(3):
        await asyncio.wait_for(principal._run_router(_router(intervalo=0), ARGS), timeout=1)
        await asyncio.sleep(0)
    assert enviados == [["ping", "saude", "mikrotik.collector_heartbeat"]] * 3
    assert estado["traceroutes"] == 1  # o anterior ainda roda: nao empilha outro na RB

    estado["liberar"].set()
    await principal._traceroute_tasks["frigorifico"]
    assert enviados[-1] == ["salto"]


@pytest.mark.asyncio
async def test_traceroute_respeita_o_intervalo(cenario):
    _, estado = cenario
    estado["liberar"].set()
    for _ in range(3):
        await principal._run_router(_router(), ARGS)
        await principal._traceroute_tasks["frigorifico"]
    assert estado["traceroutes"] == 1


@pytest.mark.asyncio
async def test_falha_do_traceroute_nao_derruba_o_ciclo(cenario):
    enviados, estado = cenario
    estado["falhar"] = True
    for _ in range(2):
        await principal._run_router(_router(intervalo=0), ARGS)
        await principal._traceroute_tasks["frigorifico"]
    assert estado["traceroutes"] == 2
    assert len(enviados) == 2
