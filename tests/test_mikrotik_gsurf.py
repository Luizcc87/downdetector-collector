"""Contingencia do TEF (GSurf): leitura do estado dos tuneis e opcoes novas dos links."""
from unittest.mock import MagicMock, patch

import pytest

import mikrotik.__main__ as principal
from mikrotik.client import MikrotikClient
from mikrotik.config import GsurfConfig, LinkConfig, RouterConfig, load_routers_from_path
from mikrotik.health import GsurfState, RouterHealthClient

CFG = GsurfConfig("CCZ - GSurf NAT A (Brphonia)", "CCZ - GSurf NAT B (GloboInfo)",
                  "CCZ - GSurf tunel A", "CCZ - GSurf tunel B")


def _router(**extra) -> RouterConfig:
    return RouterConfig(unit="matriz", host="1.2.3.4", api_port=8729, use_ssl=True, username="u", password="p",
                        branch="v7", zabbix_host="h", poll_interval=60, **extra)


def _nat(a_desligada=False, b_desligada=True):
    # Campos lidos da RB Matriz em 27/12/2026.
    return [{"chain": "srcnat", "action": "accept", "packets": 24633, "disabled": False,
             "comment": "CCZ - GSurf NAT: origem interna sem masquerade - Mudanca 131"},
            {"action": "src-nat", "packets": 225, "disabled": a_desligada, "comment": CFG.nat_a},
            {"action": "src-nat", "packets": 6, "disabled": b_desligada, "comment": CFG.nat_b}]


def _politica(a="established", b="established"):
    return [{"dst-address": "0.0.0.0/0", "template": True},
            {"ph2-state": a, "disabled": False, "comment": "CCZ - GSurf tunel A - Mudanca 131"},
            {"ph2-state": b, "disabled": False, "comment": "CCZ - GSurf tunel B - Mudanca 131"}]


def _ler(nat, politica):
    api = MagicMock(side_effect=lambda cmd, **kw: iter(
        {"/ip/firewall/nat/print": nat, "/ip/ipsec/policy/print": politica}[cmd]))
    with patch.object(RouterHealthClient, "_connect", return_value=api):
        return RouterHealthClient(_router()).get_gsurf(CFG)


def test_estado_normal():
    assert _ler(_nat(), _politica()) == GsurfState(1, 225, 6, True, True)


@pytest.mark.parametrize("a,b,esperado", [(True, False, 2), (True, True, 0), (False, False, 3)])
def test_tunel_em_uso(a, b, esperado):
    assert _ler(_nat(a, b), _politica()).em_uso == esperado


def test_fase_2_fora():
    e = _ler(_nat(), _politica(a="no-phase2"))
    assert (e.ipsec_a, e.ipsec_b) == (False, True)


def test_linha_ausente_nao_vira_tunel_fora():
    assert _ler(_nat()[:2], _politica()) is None
    assert _ler(_nat(), _politica()[:2]) is None


def test_rb_inacessivel():
    with patch.object(RouterHealthClient, "_connect", side_effect=OSError("sem rota")):
        assert RouterHealthClient(_router()).get_gsurf(CFG) is None


def test_ping_usa_a_quantidade_e_a_origem_do_link():
    link = LinkConfig("gsurf-a", "main", ["172.27.220.76"], (("src-address", "10.255.41.1"),), ping_count=3,
                      traceroute=False)
    api = MagicMock(side_effect=lambda cmd, **kw: iter([{"time": "22ms34us"}, {"time": "22ms"}, {"status": "timeout"}]))
    with patch.object(MikrotikClient, "_connect", return_value=api):
        r = MikrotikClient(_router(links=[link])).ping_link(link, "172.27.220.76")
    assert api.call_args.kwargs == {"address": "172.27.220.76", "count": "3", "src-address": "10.255.41.1"}
    assert (r.sent, r.received, r.packet_loss_pct) == (3, 2, 33.3)


@pytest.mark.asyncio
async def test_traceroute_pula_o_link_marcado():
    tracados = []

    class Cliente:
        def traceroute_link(self, link, target, count, max_hops):
            tracados.append(link.name)
            return []

    links = [LinkConfig("brphonia", "to_brphonia", ["1.1.1.1"]),
             LinkConfig("gsurf-a", "main", ["172.27.220.76"], traceroute=False)]
    await principal._collect_traceroute(_router(links=links), Cliente(), [])
    assert tracados == ["brphonia"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cfg,estado,esperadas", [
    (CFG, GsurfState(2, 225, 6, False, True), {"mikrotik.gsurf.em_uso": 2, "mikrotik.gsurf.conexoes[a]": 225,
     "mikrotik.gsurf.conexoes[b]": 6, "mikrotik.gsurf.ipsec[a]": 0, "mikrotik.gsurf.ipsec[b]": 1}),
    (CFG, None, {}), (None, GsurfState(1, 0, 0, True, True), {})])
async def test_metricas_enviadas(cfg, estado, esperadas):
    health = MagicMock()
    health.get_system_resource.return_value = None
    health.get_vpn_tunnels.return_value = []
    health.get_new_logs.return_value = ([], None)
    health.get_gsurf.return_value = estado
    metricas: list = []
    await principal._collect_health(_router(gsurf=cfg), health, metricas)
    assert dict(metricas) == esperadas


def _carregar(tmp_path, extra_link="", extra_rb=""):
    arq = tmp_path / "r.yaml"
    arq.write_text("routers:\n  - {unit: m, host: h, username: u, password: p, branch: v7, zabbix_host: z" + extra_rb +
                   ",\n     links: [{name: l, routing_table: main, targets: ['1.1.1.1']" + extra_link + "}]}\n", encoding="utf-8")
    return load_routers_from_path(arq)[0]


def test_config_padrao_nao_muda(tmp_path):
    r = _carregar(tmp_path)
    assert (r.gsurf, r.links[0].ping_count, r.links[0].traceroute) == (None, None, True)


def test_config_completa(tmp_path):
    r = _carregar(tmp_path, ", ping_count: 3, traceroute: false",
                  ", gsurf: {nat_a: A, nat_b: B, tunel_a: C, tunel_b: D}")
    assert (r.gsurf, r.links[0].ping_count, r.links[0].traceroute) == (GsurfConfig("A", "B", "C", "D"), 3, False)


@pytest.mark.parametrize("link,rb", [(", ping_count: 0", ""), (", ping_count: tres", ""), ("", ", gsurf: {nat_a: A}")])
def test_config_invalida(tmp_path, link, rb):
    with pytest.raises(ValueError):
        _carregar(tmp_path, link, rb)
