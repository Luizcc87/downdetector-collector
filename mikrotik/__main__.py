"""Entry point do daemon de teste de link por rota (Mikrotik).

Modulo irmao de collector/__main__.py -- processo/servico Swarm separado,
com seu proprio ciclo de vida. Reaproveita apenas collector/zabbix_sink.py
(generico o bastante: um ZabbixSink por host Zabbix de destino).

Ver 07-Propostas-Melhoria/2026-09-04_geral_monitoramento_links-wan-pbr-rotas-mikrotik.md
no repo Analise-TI-CCZaleski para o desenho completo (secoes 2-4).
"""
from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
import time
from pathlib import Path

import structlog

from collector.zabbix_sink import Metric, ZabbixSink
from mikrotik.client import MikrotikClient, _is_ip
from mikrotik.config import GATEWAY_SENTINEL, RouterConfig, load_routers_from_path
from mikrotik.health import RouterHealthClient
from mikrotik.scheduler import FixedIntervalScheduler

structlog.configure(
    processors=[
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.JSONRenderer(),
    ]
)
log = structlog.get_logger("mikrotik")

DEFAULT_CONFIG = Path("/etc/downdetector-collector/routers.yaml")

# Estado de paginacao dos logs por unidade -- vive no processo, nao e
# persistido entre restarts do coletor (aceitavel: na pior hipotese perde-se
# o log do intervalo entre a queda e o restart, nao um dado critico de
# disponibilidade como o teste de link).
_last_log_id: dict[str, str | None] = {}

# Timestamp (monotonic) da ultima rodada de traceroute por unidade -- controla
# o intervalo maior (router.traceroute_interval_s), independente do
# poll_interval do ping. Tambem em memoria, mesmo raciocinio do log acima.
_last_traceroute_run: dict[str, float] = {}

# Traceroute em andamento por unidade: roda fora do ciclo (ver _start_traceroute_if_due).
_traceroute_tasks: dict[str, asyncio.Task[None]] = {}

TRACEROUTE_MAX_HOPS = 15


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="mikrotik-link-monitor")
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--zabbix-server", default=os.environ.get("ZABBIX_SERVER", "127.0.0.1"))
    ap.add_argument("--zabbix-port", type=int, default=int(os.environ.get("ZABBIX_PORT", "10051")))
    return ap.parse_args()


def _metric_suffix(link_name: str, target_label: str) -> str:
    # target_label pode ser IP, hostname, ou "gateway" (alvo dinamico) --
    # normaliza pra nao quebrar a chave Zabbix.
    return f"{link_name}.{target_label.replace(':', '_')}"


async def _collect_links(router: RouterConfig, client: MikrotikClient, metrics: list[Metric]) -> bool:
    any_link_ok = False
    for link in router.links:
        for target in link.targets:
            if target == GATEWAY_SENTINEL:
                resolved = await asyncio.to_thread(client.resolve_gateway, link)
                if resolved is None:
                    log.warning("gateway_resolve_skipped", unit=router.unit, link=link.name)
                    continue
                actual_target = resolved
                metric_label = "gateway"  # chave estavel -- ver mikrotik/config.py
            else:
                actual_target = target
                metric_label = target

            result = await asyncio.to_thread(client.ping_link, link, actual_target)
            suffix = _metric_suffix(link.name, metric_label)
            metrics.append((f"mikrotik.link.available[{suffix}]", 1 if result.ok else 0))
            metrics.append((f"mikrotik.link.loss_pct[{suffix}]", result.packet_loss_pct))
            if result.avg_rtt_ms is not None:
                metrics.append((f"mikrotik.link.rtt_ms[{suffix}]", result.avg_rtt_ms))
            any_link_ok = any_link_ok or result.ok
            log.info(
                "link_probe_done",
                unit=router.unit, link=link.name, target=actual_target, target_label=metric_label,
                ok=result.ok, rtt_ms=result.avg_rtt_ms, loss_pct=result.packet_loss_pct,
            )
    return any_link_ok


def _is_traceroute_target(target: str, is_first: bool) -> bool:
    """Decide quais targets de um link ganham traceroute (nao TODOS -- custo
    de CPU escala com quantidade). Sempre traca o primeiro (a ancora publica,
    referencia geral do link); alem disso, qualquer target que seja um
    HOSTNAME (nao IP, nao o sentinela de gateway) -- e um servico critico
    nomeado de proposito (ex.: nfe.svrs.rs.gov.br), nao uma ancora generica,
    entao vale a pena ver o caminho ate ele especificamente."""
    if is_first:
        return True
    if target == GATEWAY_SENTINEL:
        return False
    return not _is_ip(target)


async def _collect_traceroute(router: RouterConfig, client: MikrotikClient, metrics: list[Metric]) -> None:
    """Roda /tool/traceroute por link, num intervalo BEM maior que o ping
    (router.traceroute_interval_s, controlado em _start_traceroute_if_due) -- Fase 5 da proposta, "traceroute sob
    gatilho ou intervalo maior". MVP usa intervalo fixo (mais simples e
    robusto que decidir gatilho dinamico); intervalo tipico 15min evita
    sobrecarregar a CPU do roteador com hop-a-hop constante.

    Traca a ancora publica de cada link (comparar o CAMINHO entre links) E
    qualquer servico critico nomeado por hostname (ex.: SEFAZ) -- ver
    _is_traceroute_target(). Chave do item inclui o alvo (mesmo padrao de
    _metric_suffix do ping), porque agora pode haver mais de um traceroute
    por link.
    """
    for link in router.links:
        if not link.traceroute:
            continue
        for i, target in enumerate(link.targets):
            if not _is_traceroute_target(target, is_first=(i == 0)):
                continue
            hops = await asyncio.to_thread(client.traceroute_link, link, target, 3, TRACEROUTE_MAX_HOPS)
            suffix = _metric_suffix(link.name, target)
            for h in hops:
                metrics.append((f"mikrotik.traceroute.hop_address[{suffix},{h.hop}]", h.address or ""))
                if h.avg_rtt_ms is not None:
                    metrics.append((f"mikrotik.traceroute.hop_rtt_ms[{suffix},{h.hop}]", h.avg_rtt_ms))
                if h.loss_pct is not None:
                    metrics.append((f"mikrotik.traceroute.hop_loss_pct[{suffix},{h.hop}]", h.loss_pct))
            # Total de saltos ate o destino (ou ate TRACEROUTE_MAX_HOPS, se
            # nao alcancou) -- metrica numerica simples, direto pro Zabbix
            # sem precisar contar linhas na hora de exibir.
            metrics.append((f"mikrotik.traceroute.hop_count[{suffix}]", len(hops)))
            log.info(
                "traceroute_collected", unit=router.unit, link=link.name, target=target,
                hop_count=len(hops), last_hop=hops[-1].address if hops else None,
            )


async def _collect_health(router: RouterConfig, health: RouterHealthClient, metrics: list[Metric]) -> None:
    resource = await asyncio.to_thread(health.get_system_resource)
    if resource is not None:
        metrics.append(("mikrotik.system.cpu_load_pct", resource.cpu_load_pct))
        metrics.append(("mikrotik.system.free_memory_bytes", resource.free_memory_bytes))
        metrics.append(("mikrotik.system.total_memory_bytes", resource.total_memory_bytes))
        if resource.uptime_seconds is not None:
            metrics.append(("mikrotik.system.uptime_seconds", resource.uptime_seconds))
        log.info(
            "system_resource_collected", unit=router.unit,
            cpu_load_pct=resource.cpu_load_pct, free_memory_bytes=resource.free_memory_bytes,
        )
    else:
        log.warning("system_resource_skipped", unit=router.unit)

    if router.monitored_interfaces:
        traffic = await asyncio.to_thread(health.get_interface_traffic, router.monitored_interfaces)
        for t in traffic:
            metrics.append((f"mikrotik.interface.rx_bps[{t.name}]", t.rx_bps))
            metrics.append((f"mikrotik.interface.tx_bps[{t.name}]", t.tx_bps))
        log.info("interface_traffic_collected", unit=router.unit, count=len(traffic))

    tunnels = await asyncio.to_thread(health.get_vpn_tunnels)
    for tun in tunnels:
        metrics.append((f"mikrotik.vpn.tunnel_up[{tun.name}]", 1 if tun.up else 0))
    if tunnels:
        log.info(
            "vpn_tunnels_collected", unit=router.unit, count=len(tunnels),
            down=[t.name for t in tunnels if not t.up],
        )

    if router.gsurf is not None:
        gsurf = await asyncio.to_thread(health.get_gsurf, router.gsurf)
        if gsurf is not None:
            metrics += [
                ("mikrotik.gsurf.em_uso", gsurf.em_uso),
                ("mikrotik.gsurf.conexoes[a]", gsurf.conexoes_a),
                ("mikrotik.gsurf.conexoes[b]", gsurf.conexoes_b),
                ("mikrotik.gsurf.ipsec[a]", int(gsurf.ipsec_a)),
                ("mikrotik.gsurf.ipsec[b]", int(gsurf.ipsec_b)),
            ]
            log.info("gsurf_collected", unit=router.unit, em_uso=gsurf.em_uso,
                     ipsec_a=gsurf.ipsec_a, ipsec_b=gsurf.ipsec_b)

    since_id = _last_log_id.get(router.unit)
    entries, new_since_id = await asyncio.to_thread(health.get_new_logs, since_id)
    _last_log_id[router.unit] = new_since_id
    for entry in entries:
        # item tipo Log no Zabbix -- valor e o texto, timestamp e "agora"
        # (o clock exato do roteador nao chega ao zabbix_sender sem usar o
        # protocolo trapper com -T, fora do escopo do ZabbixSink atual;
        # aceitavel, a ordem relativa entre entradas se mantem).
        metrics.append((f"mikrotik.log.entry", f"[{entry.topics}] {entry.message}"))
    if entries:
        log.info("log_entries_collected", unit=router.unit, count=len(entries))


async def _run_traceroute(router: RouterConfig, sink: ZabbixSink) -> None:
    client = MikrotikClient(router)  # sessao propria: o ciclo de ping segue usando a dele
    metrics: list[Metric] = []
    try:
        with client.sessao():
            await _collect_traceroute(router, client, metrics)
        if metrics:
            await asyncio.to_thread(sink.send, metrics)
    except Exception as exc:
        log.error("traceroute_failed", unit=router.unit, error=str(exc))


def _start_traceroute_if_due(router: RouterConfig, sink: ZabbixSink) -> None:
    """Dispara o traceroute em paralelo ao ciclo.

    Num link morto cada traceroute leva ~90 s; dentro do ciclo, segurava ping,
    saude e envio por ~4 min. Nunca ha dois ao mesmo tempo na mesma RB.
    """
    running = _traceroute_tasks.get(router.unit)
    if running is not None and not running.done():
        return
    last_run = _last_traceroute_run.get(router.unit)
    if last_run is not None and time.monotonic() - last_run < router.traceroute_interval_s:
        return
    _last_traceroute_run[router.unit] = time.monotonic()
    _traceroute_tasks[router.unit] = asyncio.create_task(_run_traceroute(router, sink))


async def _run_router(router: RouterConfig, args: argparse.Namespace) -> None:
    sink = ZabbixSink(args.zabbix_server, args.zabbix_port, router.zabbix_host)
    client = MikrotikClient(router)
    health = RouterHealthClient(router)
    metrics: list[Metric] = []

    # Uma conexao por cliente no ciclo inteiro (antes: uma por operacao, cada uma
    # um login/logout no log da RB) -- ver mikrotik/sessao.py
    with client.sessao(), health.sessao():
        any_link_ok = await _collect_links(router, client, metrics)
        await _collect_health(router, health, metrics)

    # Heartbeat sempre enviado, mesmo se tudo mais falhar -- distingue
    # "link/servico caido" (dado chegou, valor ruim) de "coletor quebrado"
    # (dado nao chega mais), mesmo padrao ja usado no template Downdetector.
    metrics.append(("mikrotik.collector_heartbeat", int(time.time())))
    if not any_link_ok and router.links:
        log.warning("router_all_links_down", unit=router.unit)

    try:
        await asyncio.to_thread(sink.send, metrics)
    except Exception as exc:
        log.error("sink_send_failed", unit=router.unit, error=str(exc))

    _start_traceroute_if_due(router, sink)


async def run(args: argparse.Namespace) -> None:
    routers = load_routers_from_path(args.config)
    log.info("config_loaded", count=len(routers), path=str(args.config))

    scheduler = FixedIntervalScheduler(
        routers, lambda router: _run_router(router, args)
    )

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _handle_term() -> None:
        log.info("term_received_stopping")
        stop_event.set()
        scheduler.stop()

    loop.add_signal_handler(signal.SIGTERM, _handle_term)
    loop.add_signal_handler(signal.SIGINT, _handle_term)

    await scheduler.run()


def main() -> int:
    args = parse_args()
    asyncio.run(run(args))
    return 0


if __name__ == "__main__":
    sys.exit(main())
