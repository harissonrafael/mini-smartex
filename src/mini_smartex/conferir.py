"""Confere os arquivos JSONL do coletor: contagem, duplicatas, buracos e qualidade.

Uso:
    uv run conferir                 # pasta ./dados
    uv run conferir dados1 dados2   # várias pastas
    uv run conferir --intervalo 1 --ultimos 3

Para cada arquivo, mostra:
- leituras e varreduras (instantes distintos) e quantas tags por varredura;
- **duplicadas**: o mesmo `id` mais de uma vez. Com o store-and-forward a
  entrega é "pelo menos uma vez", então duplicata é possível, e quem grava
  precisa descartá-la pelo `id`;
- **fora de ordem**: leituras que chegaram depois de outras mais novas (o
  buffer reenviando um atraso, por exemplo);
- **buracos**: intervalos sem varredura maiores que 1,5 × o intervalo;
- contagem por qualidade (Good, Uncertain, Bad).
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime
from pathlib import Path


def conferir_arquivo(caminho: Path, intervalo: float) -> dict:
    ids: Counter[str] = Counter()
    por_instante: Counter[str] = Counter()
    qualidade: Counter[str] = Counter()
    fora_de_ordem = 0
    ultimo: datetime | None = None
    with open(caminho, encoding="utf-8") as arquivo:
        for linha in arquivo:
            if not linha.strip():
                continue
            leitura = json.loads(linha)
            ids[leitura["id"]] += 1
            por_instante[leitura["ts"]] += 1
            qualidade[leitura["qualidade"]] += 1
            ts = datetime.fromisoformat(leitura["ts"])
            if ultimo is not None and ts < ultimo:
                fora_de_ordem += 1
            ultimo = ts if ultimo is None else max(ultimo, ts)

    instantes = sorted(datetime.fromisoformat(t) for t in por_instante)
    buracos = [
        (a, (b - a).total_seconds())
        for a, b in zip(instantes, instantes[1:])
        if (b - a).total_seconds() > 1.5 * intervalo
    ]
    return {
        "leituras": sum(ids.values()),
        "varreduras": len(instantes),
        "tags_por_varredura": sorted(set(por_instante.values())),
        "duplicadas": sum(n - 1 for n in ids.values() if n > 1),
        "fora_de_ordem": fora_de_ordem,
        "duracao_s": (instantes[-1] - instantes[0]).total_seconds() if instantes else 0.0,
        "buracos": buracos,
        "qualidade": dict(qualidade),
    }


def formatar(caminho: Path, r: dict) -> str:
    linhas = [
        f"{caminho}",
        f"  {r['leituras']} leituras, {r['varreduras']} varreduras em {r['duracao_s']:.0f} s, "
        f"tags por varredura: {r['tags_por_varredura']}",
        f"  duplicadas: {r['duplicadas']} | fora de ordem: {r['fora_de_ordem']} | qualidade: {r['qualidade']}",
    ]
    if r["buracos"]:
        total = sum(s for _, s in r["buracos"])
        detalhes = ", ".join(f"{a:%H:%M:%S} ({s:.0f} s)" for a, s in r["buracos"][:5])
        mais = f" e mais {len(r['buracos']) - 5}" if len(r["buracos"]) > 5 else ""
        linhas.append(f"  buracos: {len(r['buracos'])} ({total:.0f} s no total): {detalhes}{mais}")
    else:
        linhas.append("  buracos: nenhum")
    return "\n".join(linhas)


def main() -> None:
    parser = argparse.ArgumentParser(description="Confere os JSONL gravados pelo coletor")
    parser.add_argument("pastas", nargs="*", default=["dados"])
    parser.add_argument("--intervalo", type=float, default=1.0, help="intervalo de varredura usado na coleta (s)")
    parser.add_argument("--ultimos", type=int, default=None, help="só os N arquivos mais recentes de cada pasta")
    args = parser.parse_args()

    for pasta in map(Path, args.pastas):
        arquivos = sorted(pasta.glob("leituras-*.jsonl"))
        if args.ultimos:
            arquivos = arquivos[-args.ultimos :]
        if not arquivos:
            print(f"{pasta}: nenhum arquivo leituras-*.jsonl")
        for caminho in arquivos:
            print(formatar(caminho, conferir_arquivo(caminho, args.intervalo)))


if __name__ == "__main__":
    main()
