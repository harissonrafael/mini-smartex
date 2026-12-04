"""Testes do coletor v1 (24/11). Não precisam de rede nem do simulador."""

import asyncio
import json
import logging
from datetime import datetime, timedelta

import pytest

from mini_smartex import coletor, mapa
from mini_smartex.dicionario import Tag
from mini_smartex.processo import PRESSAO_MASSA, Extrusora

TEMP = Tag(
    tag="EXT01_TEMP_ZONA1", nome="Zona 1", unidade="°C", tipo_bruto="FLOAT32", registrador=0,
    bit=None, ordem_palavras="ABCD", escala=1.0, offset=0.0, frequencia_s=5.0,
    faixa_min=0.0, faixa_max=350.0,
)
PRESSAO = Tag(
    tag=PRESSAO_MASSA, nome="Pressão", unidade="bar", tipo_bruto="AI_4_20MA", registrador=14,
    bit=None, ordem_palavras="ABCD", escala=1.0, offset=0.0, frequencia_s=1.0,
    faixa_min=0.0, faixa_max=500.0, faixa_instrumento=(0.0, 500.0),
)
TAGS = [TEMP, PRESSAO]


def registradores(fio_rompido: bool = False) -> dict[int, int]:
    extrusora = Extrusora(semente=1, falhas_aleatorias=False)
    falhas = {PRESSAO_MASSA: 0.0} if fio_rompido else {}
    return mapa.montar_registradores(TAGS, extrusora.passo(), falhas)


class DestinoMemoria:
    def __init__(self, atraso: float = 0.0) -> None:
        self.lotes: list[list[coletor.Leitura]] = []
        self.atraso = atraso
        self.fechado = False

    async def gravar(self, lote):
        await asyncio.sleep(self.atraso)
        self.lotes.append(list(lote))

    async def fechar(self):
        self.fechado = True

    @property
    def leituras(self):
        return [l for lote in self.lotes for l in lote]


def leitor_falso(respostas):
    """Devolve as respostas em sequência e depois repete a última."""
    respostas = list(respostas)

    async def ler():
        return respostas.pop(0) if len(respostas) > 1 else respostas[0]

    return ler


# ---------------------------------------------------------------- montar_leituras
def test_uma_leitura_por_tag_com_id_unico():
    from mini_smartex import tempo

    ts = tempo.agora()
    leituras = coletor.montar_leituras(TAGS, registradores(), ts)
    assert [l.tag for l in leituras] == [TEMP.tag, PRESSAO_MASSA]
    assert leituras[0].id == f"{TEMP.tag}@{ts.isoformat()}"
    assert all(l.qualidade == coletor.GOOD and l.status is None for l in leituras)


def test_fio_rompido_vira_bad_com_valor_nulo():
    from mini_smartex import tempo

    pressao = coletor.montar_leituras(TAGS, registradores(fio_rompido=True), tempo.agora())[1]
    assert pressao.valor is None
    assert (pressao.qualidade, pressao.status) == (coletor.BAD, "BadSensorFailure")


def test_json_tem_timestamp_com_fuso():
    from mini_smartex import tempo

    linha = json.loads(coletor.montar_leituras(TAGS, registradores(), tempo.agora())[0].para_json())
    assert linha["ts"][-6] in "+-"  # ex.: ...-03:00
    assert set(linha) == {"id", "ts", "tag", "valor", "qualidade", "status"}


# ---------------------------------------------------------------- produtor/consumidor
def test_coleta_grava_em_lotes_e_para_limpo():
    destino = DestinoMemoria()
    contadores = asyncio.run(
        coletor.coletar(
            leitor_falso([registradores()]), TAGS, destino,
            intervalo=0.02, tamanho_lote=4, espera_lote=0.05, duracao=0.2,
        )
    )
    assert destino.fechado
    assert contadores.varreduras >= 5
    assert len(destino.leituras) == contadores.varreduras * len(TAGS)  # nada perdido na saída
    assert max(len(lote) for lote in destino.lotes) <= 4


def test_falha_de_leitura_e_contada_e_nao_derruba_o_coletor():
    destino = DestinoMemoria()
    contadores = asyncio.run(
        coletor.coletar(
            leitor_falso([None, None, registradores()]), TAGS, destino,
            intervalo=0.02, espera_lote=0.05, duracao=0.15,
        )
    )
    assert contadores.falhas_leitura == 2
    assert contadores.varreduras >= 1


def test_destino_lento_enche_a_fila_e_o_produtor_descarta_sem_atrasar():
    destino = DestinoMemoria(atraso=0.5)  # cada gravação demora 0,5 s
    contadores = asyncio.run(
        coletor.coletar(
            leitor_falso([registradores()]), TAGS, destino,
            intervalo=0.01, tamanho_fila=6, tamanho_lote=2, espera_lote=0.01,
            duracao=0.3, tempo_drenagem=2.0,
        )
    )
    assert contadores.varreduras >= 15  # o ritmo de leitura não caiu
    assert contadores.descartadas > 0
    assert len(destino.leituras) + contadores.descartadas == contadores.varreduras * len(TAGS)


def test_ritmo_fixo_nao_escorrega():
    async def lento():
        await asyncio.sleep(0.05)  # leitura que gasta 50 % do intervalo
        return registradores()

    # Tempos na casa das centenas de ms de propósito: no Windows o relógio do
    # asyncio anda em passos de ~15,6 ms, e intervalos de 10 ms ficam distorcidos.
    contadores = asyncio.run(
        coletor.coletar(lento, TAGS, DestinoMemoria(), intervalo=0.1, espera_lote=0.1, duracao=2.0)
    )
    # Com sleep(intervalo) simples seriam ~2/0,15 ≈ 13 varreduras; com taxa fixa, ~20
    assert contadores.varreduras >= 17


def test_destino_jsonl(tmp_path):
    from mini_smartex import tempo

    destino = coletor.DestinoJsonl(tmp_path)
    leituras = coletor.montar_leituras(TAGS, registradores(), tempo.agora())
    asyncio.run(destino.gravar(leituras))
    arquivos = list(tmp_path.glob("leituras-*.jsonl"))
    assert len(arquivos) == 1
    linhas = arquivos[0].read_text(encoding="utf-8").splitlines()
    assert [json.loads(l)["tag"] for l in linhas] == [TEMP.tag, PRESSAO_MASSA]


def _gravar_em(destino, *momentos):
    for ts in momentos:
        asyncio.run(destino.gravar(coletor.montar_leituras(TAGS, registradores(), ts)))


def test_nome_do_arquivo_tem_data_e_hora_da_primeira_leitura(tmp_path):
    from mini_smartex import tempo

    inicio = datetime(2026, 12, 1, 14, 30, 5, tzinfo=tempo.FUSO)
    _gravar_em(coletor.DestinoJsonl(tmp_path), inicio, inicio + timedelta(seconds=1))
    arquivos = [p.name for p in tmp_path.glob("leituras-*.jsonl")]
    assert arquivos == ["leituras-2026-12-01T14-30-05.jsonl"]  # sem ':' (Windows)


def test_duas_execucoes_no_mesmo_dia_nao_se_misturam(tmp_path):
    from mini_smartex import tempo

    manha = datetime(2026, 12, 1, 9, 0, 0, tzinfo=tempo.FUSO)
    tarde = datetime(2026, 12, 1, 15, 0, 0, tzinfo=tempo.FUSO)
    _gravar_em(coletor.DestinoJsonl(tmp_path), manha)
    _gravar_em(coletor.DestinoJsonl(tmp_path), tarde)  # outra execução, outro destino
    assert sorted(p.name for p in tmp_path.glob("leituras-*.jsonl")) == [
        "leituras-2026-12-01T09-00-00.jsonl",
        "leituras-2026-12-01T15-00-00.jsonl",
    ]


def test_virada_do_dia_abre_arquivo_novo(tmp_path):
    from mini_smartex import tempo

    antes = datetime(2026, 12, 1, 23, 59, 59, tzinfo=tempo.FUSO)
    _gravar_em(coletor.DestinoJsonl(tmp_path), antes, antes + timedelta(seconds=1), antes + timedelta(seconds=2))
    arquivos = {p.name: len(p.read_text(encoding="utf-8").splitlines()) for p in tmp_path.glob("leituras-*.jsonl")}
    assert arquivos == {
        "leituras-2026-12-01T23-59-59.jsonl": 2,  # 1 varredura × 2 tags
        "leituras-2026-12-02T00-00-00.jsonl": 4,  # 2 varreduras × 2 tags
    }


@pytest.mark.parametrize("diag", list(coletor.QUALIDADE_POR_DIAGNOSTICO))
def test_todo_diagnostico_tem_qualidade(diag):
    qualidade, _ = coletor.QUALIDADE_POR_DIAGNOSTICO[diag]
    assert qualidade in (coletor.GOOD, coletor.UNCERTAIN, coletor.BAD)


# ---------------------------------------------------------------- status periódico
def test_linha_status_mostra_so_o_periodo():
    anterior = {"varreduras": 10, "falhas_leitura": 2, "puladas": 0, "descartadas": 0}
    atual = {"varreduras": 10, "falhas_leitura": 7, "puladas": 1, "descartadas": 0}
    assert coletor.linha_status(atual, anterior, 11, 1000, "CLP fora há 5 s") == (
        "0 varreduras, 5 falhas, 1 puladas, 0 descartadas | fila 11/1000 | CLP fora há 5 s"
    )


def test_linha_status_mostra_perdidas_so_quando_ha_no_periodo():
    base = {"varreduras": 5, "falhas_leitura": 0, "puladas": 0, "descartadas": 0}
    sem_novas = coletor.linha_status({**base, "perdidas": 50}, {**base, "perdidas": 50}, 0, 1000)
    com_novas = coletor.linha_status({**base, "perdidas": 80}, {**base, "perdidas": 50}, 0, 1000)
    assert "perdidas" not in sem_novas  # perdas antigas não poluem o status de agora
    assert "30 perdidas" in com_novas


def test_status_aparece_no_log_durante_a_coleta(caplog):
    caplog.set_level(logging.INFO, logger="coletor")
    asyncio.run(
        coletor.coletar(
            leitor_falso([registradores()]), TAGS, DestinoMemoria(),
            intervalo=0.02, espera_lote=0.05, duracao=0.5, status=0.1, situacao=lambda: "CLP teste",
        )
    )
    status = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Status")]
    assert len(status) >= 3  # apareceu antes do resumo final, várias vezes
    assert all("| fila " in s and s.endswith("| CLP teste") for s in status)


def test_sem_status_nao_ha_linha_de_status(caplog):
    caplog.set_level(logging.INFO, logger="coletor")
    asyncio.run(
        coletor.coletar(leitor_falso([registradores()]), TAGS, DestinoMemoria(), intervalo=0.02, duracao=0.2)
    )
    assert not any(r.getMessage().startswith("Status") for r in caplog.records)
