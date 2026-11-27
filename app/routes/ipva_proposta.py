from datetime import date

from flask import Blueprint, render_template, request, jsonify, redirect, url_for, g
from flask_login import login_required, current_user

from app import db
from app.models.cliente import Cliente
from app.services.auth_service import requer_permissao
from app.services.ipva_proposta_service import IpvaPropostaService
from app.services.log_service import LogService

bp = Blueprint("ipva_proposta", __name__)


def _svc() -> IpvaPropostaService:
    return IpvaPropostaService(db.session, g.escritorio_id)


def _log() -> LogService:
    return LogService(db.session, g.escritorio_id)


def _ano(padrao=None) -> int:
    try:
        return int(request.args.get("ano") or padrao or date.today().year)
    except ValueError:
        return date.today().year


def _cliente(cid):
    return db.session.query(Cliente).filter_by(id=cid, escritorio_id=g.escritorio_id).first()


@bp.route("/clientes/<int:cid>/ipva-proposta")
@login_required
@requer_permissao("visualizar_ipva")
def pagina_proposta(cid):
    cliente = _cliente(cid)
    if not cliente:
        return redirect(url_for("clientes.clientes"))
    # A proposta é feita no começo do ano para o IPVA do ano em curso.
    return render_template("ipva_proposta.html", cliente=cliente.to_dict(), ano_atual=date.today().year)


@bp.route("/api/clientes/<int:cid>/ipva-propostas", methods=["GET"])
@login_required
@requer_permissao("visualizar_ipva")
def api_listar_propostas(cid):
    if not _cliente(cid):
        return jsonify({"ok": False, "erro": "Cliente não encontrado."}), 404
    ano = _ano()
    return jsonify({
        "ano": ano,
        "itens": _svc().listar_cliente(cid, ano),
        "pode_editar": current_user.tem_permissao("gerenciar_ipva"),
    })


@bp.route("/api/veiculos/<int:vid>/ipva-proposta", methods=["PUT"])
@login_required
@requer_permissao("gerenciar_ipva")
def api_salvar_proposta(vid):
    dados = request.get_json(silent=True) or {}
    try:
        ano = int(dados.get("ano_referencia"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "erro": "Ano inválido."}), 400
    p, erro = _svc().salvar(vid, ano, dados)
    if not p:
        return jsonify({"ok": False, "erro": erro}), 400
    _log().registrar("salvar_proposta_ipva", "ipva_proposta", p.id, p.to_dict())
    return jsonify({"ok": True, "proposta": p.to_dict()})


@bp.route("/api/ipva-propostas/<int:pid>/escolher", methods=["POST"])
@login_required
@requer_permissao("gerenciar_ipva")
def api_escolher_proposta(pid):
    dados = request.get_json(silent=True) or {}
    ok, erro, detalhe = _svc().escolher(pid, dados.get("opcao", ""))
    if not ok:
        return jsonify({"ok": False, "erro": erro}), 400
    _log().registrar("escolher_proposta_ipva", "ipva_proposta", pid, detalhe)
    return jsonify({"ok": True})


@bp.route("/api/ipva-propostas/<int:pid>/desfazer", methods=["POST"])
@login_required
@requer_permissao("gerenciar_ipva")
def api_desfazer_proposta(pid):
    ok, erro, detalhe = _svc().desfazer_escolha(pid)
    if not ok:
        return jsonify({"ok": False, "erro": erro}), 400
    _log().registrar("desfazer_escolha_proposta_ipva", "ipva_proposta", pid, detalhe)
    return jsonify({"ok": True})


@bp.route("/api/ipva-propostas/<int:pid>/vencimento", methods=["PUT"])
@login_required
@requer_permissao("gerenciar_ipva")
def api_editar_vencimento_proposta(pid):
    dados = request.get_json(silent=True) or {}
    ok, erro, alteracao = _svc().editar_vencimento(pid, dados.get("vencimento", ""))
    if not ok:
        return jsonify({"ok": False, "erro": erro}), 400
    _log().registrar("editar_vencimento_proposta_ipva", "ipva_proposta", pid, alteracao)
    return jsonify({"ok": True})
