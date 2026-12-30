"""
Rotas HTML e API HTTP da aplicação InkHub.

Blueprints:
  paginas  -> páginas HTML (/, /login, /logout, /painel)
  api      -> endpoints JSON sob /api/
"""

# Integração de arquivos, respostas HTTP, persistência e autenticação.
import cloudinary.uploader
import flask as fk
from sqlalchemy.exc import IntegrityError
from sqlalchemy import or_, select
import smtplib
from email.message import EmailMessage
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from google.oauth2 import id_token
from google.auth.transport import requests

import servico
from werkzeug.security import check_password_hash, generate_password_hash
from database import SessionLocal
from models import Usuario

# ── Blueprints e respostas comuns ──────────────────────────────────────────────

# Agrupa páginas HTML em URLs sem prefixo.
paginas = fk.Blueprint("paginas", __name__)
# Agrupa os endpoints JSON sob o prefixo /api.
api     = fk.Blueprint("api", __name__, url_prefix="/api")


def _erro(mensagem, status=400):
  """Cria uma resposta JSON de erro com o status HTTP informado."""
  return fk.jsonify({"erro": mensagem}), status


def _login_obrigatorio():
  """Retorna redirect se não houver sessão ativa, ou None se ok."""
  if "usuario_id" not in fk.session:
    # Redireciona usuários anônimos para a tela de autenticação.
    return fk.redirect(fk.url_for("paginas.login_get"))
  return None


# ── Páginas públicas e autenticação ───────────────────────────────────────────

@paginas.get("/")
def leitura():
  """Página pública de catálogo / leitura."""
  return fk.render_template("leitura.html")


@paginas.get("/login")
def login_get():
  """Exibe o login, ou envia usuários autenticados ao painel."""
  if "usuario_id" in fk.session:
    return fk.redirect(fk.url_for("paginas.painel"))
  return fk.render_template("login.html", erro=None, email_salvo="")


@paginas.post("/login")
def login_post():
  """Valida credenciais e inicia a sessão do usuário."""
  email = (fk.request.form.get("email") or "").strip()
  senha = (fk.request.form.get("senha") or "").strip()

  usuario = servico.buscar_usuario_por_email(email)

  if usuario is None:
    return fk.render_template(
      "login.html",
      erro="E-mail ou senha incorretos.",
      email_salvo=email,
    ), 401

  stored = usuario.get("senha") or ""
  ok = False
  # detectar formatos de hash comuns e usar check_password_hash; caso contrário, comparar texto plano
  if stored.startswith("pbkdf2:") or stored.startswith("scrypt:") or stored.startswith("argon2:"):
    ok = check_password_hash(stored, senha)
  else:
    ok = (stored == senha)
    # se a senha no banco era texto plano e confere, migrar para hash
    if ok:
      session = SessionLocal()
      try:
        u = session.get(Usuario, usuario["id"])
        if u is not None:
          u.senha = generate_password_hash(senha)
          session.add(u)
          session.commit()
      finally:
        session.close()

  if not ok:
    return fk.render_template(
      "login.html",
      erro="E-mail ou senha incorretos.",
      email_salvo=email,
    ), 401

  session = SessionLocal()
  try:
    usuario_modelo = session.get(Usuario, usuario["id"])
    if usuario_modelo is not None and not usuario_modelo.email_verificado:
      return fk.render_template(
        "login.html",
        erro="Confirme seu e-mail antes de entrar. Verifique sua caixa de entrada.",
        email_salvo=email,
      ), 403
  finally:
    session.close()

  fk.session["usuario_id"]   = usuario["id"]
  fk.session["usuario_nome"] = usuario["nome"]
  return fk.redirect(fk.url_for("paginas.painel"))


@paginas.get("/logout")
def logout():
  """Encerra a sessão atual e retorna ao catálogo."""
  fk.session.clear()
  return fk.redirect(fk.url_for("paginas.leitura"))


@paginas.get("/verificar-email/<token>")
def verificar_email(token):
  """Confirma o cadastro do usuário usando um token assinado e temporário."""
  try:
    dados = _serializador_email().loads(
      token,
      max_age=fk.current_app.config["EMAIL_VERIFICATION_HOURS"] * 3600,
    )
  except SignatureExpired:
    return fk.render_template(
      "login.html",
      erro="O link de confirmação expirou. Solicite um novo cadastro.",
      email_salvo="",
    ), 400
  except BadSignature:
    return fk.render_template(
      "login.html",
      erro="Link de confirmação inválido.",
      email_salvo="",
    ), 400

  session = SessionLocal()
  try:
    usuario = session.get(Usuario, dados["usuario_id"])
    if usuario is None or usuario.email != dados["email"]:
      return fk.render_template(
        "login.html",
        erro="Não foi possível confirmar esta conta.",
        email_salvo="",
      ), 400
    usuario.email_verificado = True
    session.commit()
  finally:
    session.close()

  return fk.render_template(
    "login.html",
    erro=None,
    email_salvo=dados["email"],
    mensagem="E-mail confirmado! Agora você já pode entrar.",
  )


@api.post("/google-login")
def google_login():
  """Valida o ID token do Google Identity Services e inicia a sessão."""
  dados = fk.request.get_json(silent=True) or {}
  credential = dados.get("credential")
  client_id = fk.current_app.config.get("GOOGLE_CLIENT_ID")
  if not credential or not client_id:
    return _erro("Login com Google não configurado.", 503)

  try:
    info = id_token.verify_oauth2_token(
      credential,
      requests.Request(),
      client_id,
    )
  except ValueError:
    return _erro("Não foi possível validar o login do Google.", 401)

  email = (info.get("email") or "").strip()
  nome = (info.get("name") or email.split("@")[0]).strip()
  subject = info.get("sub")
  if not email or not subject:
    return _erro("A conta Google não forneceu os dados necessários.", 400)

  session = SessionLocal()
  try:
    usuario = session.scalar(
      select(Usuario).where(
        or_(Usuario.google_subject == subject, Usuario.email == email)
      )
    )
    if usuario is None:
      usuario = Usuario(
        nome=nome,
        email=email,
        senha=None,
        email_verificado=True,
        google_subject=subject,
      )
      session.add(usuario)
      session.commit()
      session.refresh(usuario)
    else:
      usuario.google_subject = subject
      usuario.email_verificado = True
      session.commit()
      session.refresh(usuario)

    fk.session["usuario_id"] = usuario.id
    fk.session["usuario_nome"] = usuario.nome
    return fk.jsonify({"ok": True, "redirect": fk.url_for("paginas.painel")})
  except Exception as e:
    session.rollback()
    return _erro(f"Falha no login com Google: {e}", 500)
  finally:
    session.close()


# ── Painel protegido ──────────────────────────────────────────────────────────

@paginas.get("/painel")
def painel():
  """Exibe o painel administrativo somente para usuários autenticados."""
  redir = _login_obrigatorio()
  if redir:
    return redir
  return fk.render_template(
    "index.html",
    usuario_nome=fk.session.get("usuario_nome", ""),
  )


# ── API pública de consulta ───────────────────────────────────────────────────

@api.get("/usuarios")
def get_usuarios():
  """Lista os usuários em formato JSON."""
  return fk.jsonify(servico.listar_usuarios())


@api.get("/obras")
def get_obras():
  """Lista as obras disponíveis no catálogo."""
  return fk.jsonify(servico.listar_obras())


@api.get("/capitulos")
def get_capitulos():
  """Lista todos os capítulos cadastrados."""
  return fk.jsonify(servico.listar_capitulos())


@api.get("/pdf_urls")
def get_pdf_urls():
  """Lista os PDFs associados às obras e capítulos."""
  return fk.jsonify(servico.listar_pdf_urls())


# ── Autorização e API de cadastro protegida ───────────────────────────────────

def _api_auth():
  """Retorna resposta 401 se não autenticado, ou None se ok."""
  if "usuario_id" not in fk.session:
    # Mantém o formato de erro consistente para chamadas de API sem login.
    return fk.jsonify({"erro": "Não autenticado."}), 401
  return None


def _serializador_email():
  """Cria o serializador usado para assinar e validar tokens de e-mail."""
  return URLSafeTimedSerializer(fk.current_app.config["SECRET_KEY"], salt="inkhub-verificacao-email")


def _enviar_verificacao(email, usuario_id):
  """Gera um link temporário e envia a mensagem de confirmação por SMTP."""
  if not email:
    return
  configuracao = fk.current_app.config
  campos_smtp_obrigatorios = ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD")
  if any(not configuracao.get(campo) for campo in campos_smtp_obrigatorios):
    raise RuntimeError(
      "Envio de e-mail não configurado. Defina SMTP_HOST, SMTP_USER e SMTP_PASSWORD no arquivo .env."
    )

  token = _serializador_email().dumps({"usuario_id": usuario_id, "email": email})
  link = fk.url_for("paginas.verificar_email", token=token, _external=True)
  mensagem = EmailMessage()
  mensagem["Subject"] = "Confirme seu e-mail no InkHub"
  mensagem["From"] = configuracao.get("SMTP_FROM") or configuracao["SMTP_USER"]
  mensagem["To"] = email
  mensagem.set_content(
    f"Olá!\n\nConfirme seu cadastro no InkHub acessando:\n{link}\n\n"
    "Se você não criou esta conta, ignore esta mensagem."
  )

  with smtplib.SMTP(configuracao["SMTP_HOST"], configuracao["SMTP_PORT"], timeout=15) as smtp:
    smtp.starttls()
    smtp.login(configuracao["SMTP_USER"], configuracao["SMTP_PASSWORD"])
    smtp.send_message(mensagem)


@api.post("/usuarios")
def criar_usuario():
  """Cria usuário via API, exigindo uma sessão autenticada."""
  negado = _api_auth()
  if negado:
    return negado
  dados = fk.request.get_json(silent=True) or {}
  try:
    return fk.jsonify(servico.cadastrar_usuario(dados)), 201
  except ValueError as e:
    return _erro(str(e))
  except IntegrityError:
    return _erro("E-mail já cadastrado.", 409)


@api.post("/obras")
def criar_obra():
  """Cria obra e associa o usuário autenticado como autor."""
  negado = _api_auth()
  if negado:
    return negado
  dados = fk.request.get_json(silent=True) or {}
  # garantir que a obra será registrada com o usuário autenticado
  dados["autor_id"] = fk.session.get("usuario_id")
  try:
    return fk.jsonify(servico.cadastrar_obra(dados)), 201
  except ValueError as e:
    return _erro(str(e))


@api.post("/capitulos")
def criar_capitulo():
  """Cria capítulo após validar a propriedade da obra."""
  negado = _api_auth()
  if negado:
    return negado
  dados = fk.request.get_json(silent=True) or {}
  # passar o id do usuário autenticado para validação de propriedade
  dados["usuario_id"] = fk.session.get("usuario_id")
  try:
    return fk.jsonify(servico.cadastrar_capitulo(dados)), 201
  except ValueError as e:
    return _erro(str(e))


@api.put("/obras/<int:obra_id>")
def atualizar_obra(obra_id):
  """Atualiza uma obra pertencente ao usuário autenticado."""
  negado = _api_auth()
  if negado:
    return negado
  dados = fk.request.get_json(silent=True) or {}
  try:
    return fk.jsonify(servico.atualizar_obra(
      obra_id,
      fk.session["usuario_id"],
      dados,
    ))
  except ValueError as e:
    return _erro(str(e), 403 if "permissão" in str(e) else 400)


@api.delete("/obras/<int:obra_id>")
def excluir_obra(obra_id):
  """Exclui uma obra pertencente ao usuário autenticado."""
  negado = _api_auth()
  if negado:
    return negado
  try:
    return fk.jsonify(servico.excluir_obra(
      obra_id,
      fk.session["usuario_id"],
    ))
  except ValueError as e:
    return _erro(str(e), 403 if "permissão" in str(e) else 400)


@api.put("/capitulos/<int:capitulo_id>")
def atualizar_capitulo(capitulo_id):
  """Atualiza um capítulo pertencente a uma obra do usuário autenticado."""
  negado = _api_auth()
  if negado:
    return negado
  dados = fk.request.get_json(silent=True) or {}
  try:
    return fk.jsonify(servico.atualizar_capitulo(
      capitulo_id,
      fk.session["usuario_id"],
      dados,
    ))
  except ValueError as e:
    return _erro(str(e), 403 if "permissão" in str(e) else 400)


@api.delete("/capitulos/<int:capitulo_id>")
def excluir_capitulo(capitulo_id):
  """Exclui um capítulo pertencente a uma obra do usuário autenticado."""
  negado = _api_auth()
  if negado:
    return negado
  try:
    return fk.jsonify(servico.excluir_capitulo(
      capitulo_id,
      fk.session["usuario_id"],
    ))
  except ValueError as e:
    return _erro(str(e), 403 if "permissão" in str(e) else 400)


# ── API protegida: dados pertencentes ao usuário atual ────────────────────────


@api.get("/minhas_obras")
def get_minhas_obras():
  """Retorna apenas as obras criadas pelo usuário da sessão."""
  negado = _api_auth()
  if negado:
    return negado
  usuario_id = fk.session.get("usuario_id")
  try:
    obras = [o for o in servico.listar_obras() if o.get('autor_id') == usuario_id]
    return fk.jsonify(obras)
  except Exception:
    return fk.jsonify([])


@api.get("/meus_capitulos")
def get_meus_capitulos():
  """Retorna capítulos associados às obras do usuário da sessão."""
  negado = _api_auth()
  if negado:
    return negado
  usuario_id = fk.session.get("usuario_id")
  try:
    minhas = [o['id'] for o in servico.listar_obras() if o.get('autor_id') == usuario_id]
    capitulos = [c for c in servico.listar_capitulos() if c.get('obra_id') in minhas]
    return fk.jsonify(capitulos)
  except Exception:
    return fk.jsonify([])


# ── Registro público a partir da tela de login ────────────────────────────────


@paginas.post("/register")
def register_post():
  """Cadastra uma conta e exige confirmação do e-mail antes do login."""
  if "usuario_id" in fk.session:
    return fk.redirect(fk.url_for("paginas.painel"))
  nome = (fk.request.form.get("nome") or "").strip()
  email = (fk.request.form.get("email") or "").strip()
  senha = (fk.request.form.get("senha") or "").strip()
  try:
    usuario = servico.cadastrar_usuario({"nome": nome, "email": email, "senha": senha})
  except IntegrityError:
    return fk.render_template("login.html", erro="E-mail já cadastrado.", email_salvo=email), 409
  except ValueError as e:
    return fk.render_template("login.html", erro=str(e), email_salvo=email), 400

  try:
    _enviar_verificacao(email, usuario["id"])
  except Exception as e:
    return fk.render_template(
      "login.html",
      erro=f"Conta criada, mas o e-mail de confirmação não pôde ser enviado: {e}",
      email_salvo=email,
    ), 502

  return fk.render_template(
    "login.html",
    erro=None,
    email_salvo=email,
    mensagem="Conta criada! Confira seu e-mail e confirme o cadastro antes de entrar.",
  ), 201


# ── API protegida para envio e registro de PDF ────────────────────────────────

@api.post("/upload_pdf")
def upload_pdf():
  """Envia PDF ao Cloudinary e registra sua URL vinculada à obra/capítulo."""
  negado = _api_auth()
  if negado:
    return negado

  arquivo = fk.request.files.get("arquivo")
  obra_id = fk.request.form.get("obra_id")
  capitulo_id = fk.request.form.get("capitulo_id")

  if not arquivo or arquivo.filename == "":
    return _erro("Nenhum arquivo enviado.")
  if not arquivo.filename.lower().endswith(".pdf"):
    return _erro("Apenas arquivos PDF são aceitos.")
  if not obra_id:
    return _erro("O campo 'obra_id' é obrigatório.")

  # Converte o identificador antes do upload para rejeitar entradas inválidas.
  try:
    obra_id_int = int(obra_id)
  except ValueError:
    return _erro("'obra_id' deve ser um número inteiro.")

  try:
    # Faz upload do fluxo recebido e pede ao Cloudinary uma URL HTTPS pública.
    resultado = cloudinary.uploader.upload(
      arquivo.stream,
      resource_type="image",
      folder="inkhub/pdfs",
      use_filename=True,
      unique_filename=True,
      overwrite=False,
    )
    url_pdf = resultado["secure_url"]
  except Exception as e:
    return _erro(f"Falha no upload para o Cloudinary: {e}", 502)

  try:
    # Persiste a URL retornada e, se presente, associa o PDF a um capítulo.
    dados_pdf = {"url": url_pdf, "obra_id": obra_id_int}
    if capitulo_id:
      dados_pdf["capitulo_id"] = int(capitulo_id)
    registro = servico.cadastrar_pdf_url(dados_pdf)
  except ValueError as e:
    return _erro(str(e))

  return fk.jsonify(registro), 201