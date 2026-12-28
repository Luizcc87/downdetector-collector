"""Parsing de routers.yaml. Fonte unica de verdade para roteadores/links monitorados.

Modulo irmao de collector/config.py -- mesma forma (dataclass congelado +
loader puro), schema diferente. Nao reaproveita ServiceConfig porque o
dominio e outro (roteador -> N links, nao 1 servico -> 1 URL).
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields
from pathlib import Path

import yaml

# CORRIGIDO em 2026-09-04 apos teste de campo real contra a Filial
# (192.168.42.2, RouterOS 6.49.10): /ping usa `routing-table=` tanto em v6
# quanto em v7 -- `routing-mark=` nao existe como parametro da ferramenta
# /ping em nenhuma das duas branches testadas ("unknown parameter").
# O que muda entre v6/v7 e SO a sintaxe de criacao da tabela/mark em
# /ip route (fora do escopo deste modulo -- ver secao 2.2 da proposta), nao
# o parametro usado aqui. `branch` fica no schema por documentacao (qual
# receita de PBR aplicar no roteador), mas nao influencia mais o /ping.
PING_ROUTING_PARAM = "routing-table"

# Sentinela para "o gateway atual desse link, resolvido a cada ciclo" em vez
# de um IP fixo em routers.yaml. Necessario para links PPPoE/dinamicos (ex.:
# GloboInfo na Filial: gateway 100.65.0.1 esta na faixa CGNAT 100.64.0.0/10,
# atribuido pelo provedor a cada negociacao PPPoE -- pode mudar numa
# reconexao). Links com gateway fixo por contrato (ex.: Brphonia Link Full,
# IP P2P) podem usar o IP literal direto, sem sentinela. Resolucao real em
# mikrotik/client.py:MikrotikClient.resolve_gateway().
GATEWAY_SENTINEL = "__gateway__"


@dataclass(frozen=True)
class GsurfConfig:
    """Contingencia do TEF: dois tuneis IPsec e a NAT ligada decide por qual os PDVs saem.
    Os textos identificam as linhas pelo `comment`, que e o que o script gsurf-failover usa."""
    nat_a: str
    nat_b: str
    tunel_a: str
    tunel_b: str


@dataclass(frozen=True)
class LinkConfig:
    name: str  # ex.: "brphonia", "globoinfo", "starlink"
    routing_table: str  # nome da tabela/mark no Mikrotik, ex.: "to_brphonia"
    targets: list[str]  # ancoras publicas + gateway do ISP (secao 3.1 da proposta)
    # RouterOS 7.24+ (Matriz, 21/12/2026): /ping e /tool/traceroute nao aceitam
    # mais `routing-table` ("unknown parameter"). Para links nessa versao, o
    # routers.yaml informa como forcar a saida pelo link: `interface` (PPPoE,
    # ponto a ponto) ou `src-address` (IP do link, link ethernet com gateway).
    # Vazio = comportamento antigo (`routing-table=<routing_table>`), que segue
    # valido na v6.
    ping_args: tuple[tuple[str, str], ...] = ()
    ping_count: int | None = None  # None = padrao do coletor (5); menos pings = ciclo mais curto (tuneis, sondas secundarias)
    traceroute: bool = True  # False: dentro de tunel IPsec o caminho nao diz nada


@dataclass(frozen=True)
class RouterConfig:
    unit: str  # ex.: "filial", "matriz", "frigorifico"
    host: str
    api_port: int
    use_ssl: bool
    username: str
    password: str
    branch: str  # "v6" ou "v7" -- so documentacao, ver PING_ROUTING_PARAM acima
    zabbix_host: str  # host Zabbix que recebe as metricas desta unidade
    poll_interval: int
    links: list[LinkConfig] = field(default_factory=list)
    # Interfaces pra medir trafego (rx/tx bps) via /interface/monitor-traffic.
    # Sem lista automatica de proposito -- evita medir VLAN/interface
    # irrelevante; unidade decide o que importa (normalmente WAN + LAN principais).
    monitored_interfaces: list[str] = field(default_factory=list)
    # Intervalo entre rodadas de /tool/traceroute por link -- BEM maior que
    # poll_interval (ping curto) de proposito: hop-a-hop constante sobrecarrega
    # a CPU de um RB750Gr3 (ver secao 4.4 da proposta). Roda contra o primeiro
    # target de cada link (normalmente a ancora publica 1.1.1.1).
    traceroute_interval_s: int = 900
    gsurf: GsurfConfig | None = None

    def routing_param(self) -> str:
        return PING_ROUTING_PARAM


_REQUIRED_ROUTER_FIELDS = ("unit", "host", "username", "password", "branch", "zabbix_host")
_REQUIRED_LINK_FIELDS = ("name", "routing_table", "targets")
_VALID_BRANCHES = ("v6", "v7")


def _merge_defaults(item: dict, defaults: dict) -> dict:
    merged = dict(defaults)
    merged.update(item)
    return merged


def _validate_router(item: dict) -> None:
    missing = [f for f in _REQUIRED_ROUTER_FIELDS if f not in item or item[f] in (None, "")]
    if missing:
        raise ValueError(f"router missing required fields: {missing}; got: {item}")
    if item["branch"] not in _VALID_BRANCHES:
        raise ValueError(f"router {item.get('unit')!r}: branch invalido {item['branch']!r}")


def _validate_link(item: dict, unit: str) -> None:
    missing = [f for f in _REQUIRED_LINK_FIELDS if f not in item or item[f] in (None, "")]
    if missing:
        raise ValueError(f"link missing required fields: {missing}; got: {item} (unit={unit})")
    if not isinstance(item["targets"], list) or not item["targets"]:
        raise ValueError(f"router {unit!r} link {item.get('name')!r}: 'targets' deve ser lista nao-vazia")


def _load_links(raw_links: list, unit: str) -> list[LinkConfig]:
    links: list[LinkConfig] = []
    seen_names: set[str] = set()
    for item in raw_links:
        if not isinstance(item, dict):
            raise ValueError(f"link entry deve ser mapping; got {type(item).__name__} (unit={unit})")
        _validate_link(item, unit)
        name = item["name"]
        if name in seen_names:
            raise ValueError(f"router {unit!r}: link duplicado {name!r}")
        seen_names.add(name)
        links.append(
            LinkConfig(
                name=name,
                routing_table=item["routing_table"],
                targets=list(item["targets"]),
                ping_args=_load_ping_args(item.get("ping_args"), unit, name),
                ping_count=_load_ping_count(item.get("ping_count"), unit, name),
                traceroute=bool(item.get("traceroute", True)),
            )
        )
    return links


_PING_ARGS_PERMITIDOS = ("interface", "src-address", "vrf")


def _load_ping_args(raw, unit: str, link: str) -> tuple[tuple[str, str], ...]:
    if raw in (None, {}):
        return ()
    if not isinstance(raw, dict):
        raise ValueError(f"router {unit!r} link {link!r}: 'ping_args' deve ser mapping")
    invalidos = [k for k in raw if k not in _PING_ARGS_PERMITIDOS]
    if invalidos:
        raise ValueError(
            f"router {unit!r} link {link!r}: ping_args aceita so {_PING_ARGS_PERMITIDOS}; got {invalidos}"
        )
    return tuple(sorted((str(k), str(v)) for k, v in raw.items()))


def _load_ping_count(raw, unit: str, link: str) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or not 1 <= raw <= 10:
        raise ValueError(f"router {unit!r} link {link!r}: 'ping_count' deve ser inteiro de 1 a 10; got {raw!r}")
    return raw


def _load_gsurf(raw, unit: str) -> GsurfConfig | None:
    if raw in (None, {}):
        return None
    campos = {f.name for f in fields(GsurfConfig)}
    if not isinstance(raw, dict) or set(raw) != campos or not all(raw.values()):
        raise ValueError(f"router {unit!r}: 'gsurf' exige os campos {sorted(campos)}")
    return GsurfConfig(**{k: str(v) for k, v in raw.items()})


def load_routers_from_path(path: Path) -> list[RouterConfig]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: root deve ser um mapping")
    defaults = raw.get("defaults", {}) or {}
    routers_raw = raw.get("routers", []) or []
    if not isinstance(routers_raw, list):
        raise ValueError(f"{path}: 'routers' deve ser uma lista")

    seen_units: set[str] = set()
    result: list[RouterConfig] = []
    for item in routers_raw:
        if not isinstance(item, dict):
            raise ValueError(f"router entry deve ser mapping; got {type(item).__name__}")
        merged = _merge_defaults(item, defaults)
        _validate_router(merged)
        unit = merged["unit"]
        if unit in seen_units:
            raise ValueError(f"duplicate unit: {unit}")
        seen_units.add(unit)
        links = _load_links(merged.get("links", []) or [], unit)
        result.append(
            RouterConfig(
                unit=unit,
                host=merged["host"],
                api_port=int(merged.get("api_port", 8729)),
                use_ssl=bool(merged.get("use_ssl", True)),
                username=merged["username"],
                password=merged["password"],
                branch=merged["branch"],
                zabbix_host=merged["zabbix_host"],
                poll_interval=int(merged.get("poll_interval", 90)),
                links=links,
                monitored_interfaces=list(merged.get("monitored_interfaces", []) or []),
                traceroute_interval_s=int(merged.get("traceroute_interval_s", 900)),
                gsurf=_load_gsurf(merged.get("gsurf"), unit),
            )
        )
    return result
