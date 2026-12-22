"""Login com PIN de pré-cadastro (documento + PIN de 6 dígitos da oficina).

O banco é compartilhado com o app da oficina: ela cadastra o cliente no balcão
com um PIN (customers.pin_hash); o cliente entra no app com documento + PIN.
O login atualiza o MESMO registro — promove origem "oficina" → "app", sem
criar conta nova — e o cliente depois completa o cadastro (senha, e-mail).
"""
from rest_framework.test import APIClient

from customer_api import services
from customer_api.models import Customer
from customer_api.serializers import pw_hash as make_password, pw_check

PIN = "123456"
DOC = "11144477735"  # CPF válido (dígitos verificadores conferem)


def _precadastro(doc=DOC, pin=PIN, email=None):
    return Customer.objects.create(
        name="João Pré", email=email, cpf=doc,
        origem="oficina", oficina_origem_doc="11222333000181",
        pin_hash=make_password(pin), pwhash=None,
    )


def _pin_login(client: APIClient, documento=DOC, pincode=PIN):
    return client.post("/api/customer/auth/pin-login", {"documento": documento, "pincode": pincode}, format="json")


def test_pin_login_loga_o_mesmo_registro_e_devolve_tokens(db):
    c = _precadastro()
    r = _pin_login(APIClient())
    assert r.status_code == 200
    body = r.json()
    assert body["access"] and body["customer"]["id"] == str(c.id)
    assert body["precadastro"] is True
    assert body["completar_cadastro"] is True
    # MESMO registro, ainda não promovido (promoção só após definir senha).
    assert Customer.objects.count() == 1
    c.refresh_from_db()
    assert c.origem == "oficina"


def test_pin_login_negado_com_pin_errado(db):
    _precadastro()
    r = _pin_login(APIClient(), pincode="000000")
    assert r.status_code == 401
    assert Customer.objects.filter(origem="app").count() == 0


def test_pin_login_negado_sem_pin_cadastrado(db):
    Customer.objects.create(name="Sem PIN", cpf=DOC, origem="oficina", oficina_origem_doc="1")
    assert _pin_login(APIClient()).status_code == 401


def test_pin_login_aceita_documento_formatado(db):
    _precadastro()
    r = _pin_login(APIClient(), documento="111.444.777-35")
    assert r.status_code == 200


def test_pin_login_segundo_login_nao_recria_nada(db):
    _precadastro()
    client = APIClient()
    assert _pin_login(client).status_code == 200
    r2 = _pin_login(APIClient())
    assert r2.status_code == 200
    assert Customer.objects.count() == 1
    # MESMO registro: nada criado; nada promovido ainda (origem continua "oficina").
    assert Customer.objects.filter(origem="oficina", cpf=DOC).count() == 1
    assert Customer.objects.filter(origem="app").count() == 0


def test_pin_login_completar_cadastro_fluxo_completo(db):
    c = _precadastro()
    # 1. Login com PIN: entra, não cria nada, não promove ainda.
    r = _pin_login(APIClient())
    assert r.status_code == 200
    assert r.json()["precadastro"] is True
    assert r.json()["completar_cadastro"] is True
    assert Customer.objects.filter(origem="oficina", cpf=DOC).count() == 1
    token = r.json()["access"]

    # 2. Completa o cadastro (senha + email): promove o MESMO registro.
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    r = client.post(
        "/api/customer/me/complete",
        {"password": "senha12345", "password_confirm": "senha12345", "email": "joao@x.com", "phone": "11999999999"},
        format="json",
    )
    assert r.status_code == 200
    c.refresh_from_db()
    assert c.origem == "app"
    assert c.email == "joao@x.com"

    # 3. Cadastro completo: o PIN foi DESTRUÍDO
    c.refresh_from_db()
    assert c.pin_hash is None
    r2 = APIClient().post("/api/customer/auth/pin-login", {"documento": DOC, "pincode": PIN}, format="json")
    assert r2.status_code == 401


def test_completar_cadastro_promove_o_registro_para_app(db):
    c = _precadastro()
    token = _pin_login(APIClient()).json()["access"]
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    r = client.post(
        "/api/customer/me/complete",
        {"password": "senha12345", "password_confirm": "senha12345", "email": "joao@x.com", "phone": "11999999999"},
        format="json",
    )
    assert r.status_code == 200
    c.refresh_from_db()
    assert c.origem == "app"


def test_pin_login_funciona_para_conta_do_app_com_pin(db):
    c = Customer.objects.create(
        name="Maria App", email="maria@x.com", cpf=DOC,
        pwhash=make_password("senha12345"), pin_hash=make_password(PIN),
    )
    r = _pin_login(APIClient())
    assert r.status_code == 200
    assert r.json()["customer"]["id"] == str(c.id)
    c.refresh_from_db()
    assert c.origem == "app"


def test_pin_login_valida_entrada(db):
    client = APIClient()
    assert _pin_login(client, documento="123", pincode=PIN).status_code == 422
    assert _pin_login(client, documento=DOC, pincode="12345").status_code == 422


def test_completar_cadastro_define_senha_e_email(db):
    c = _precadastro()
    token = _pin_login(APIClient()).json()["access"]  # entra (sem promover ainda)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    r = client.post(
        "/api/customer/me/complete",
        {"password": "senha12345", "password_confirm": "senha12345", "email": "joao@x.com", "phone": "11999999999"},
        format="json",
    )
    assert r.status_code == 200
    c.refresh_from_db()
    assert c.pwhash and pw_check("senha12345", c.pwhash)
    assert c.email == "joao@x.com"
    assert c.origem == "app"  # promovido aqui


def test_completar_cadastro_barrado_quem_ja_tem_senha(db):
    c = Customer.objects.create(
        name="Maria", email="maria2@x.com", cpf=DOC,
        pwhash=make_password("senha12345"), pin_hash=make_password(PIN),
    )
    token = _pin_login(APIClient()).json()["access"]
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    r = client.post(
        "/api/customer/me/complete",
        {"password": "outrasenha1", "password_confirm": "outrasenha1"},
        format="json",
    )
    assert r.status_code == 400
    c.refresh_from_db()
    assert pw_check("senha12345", c.pwhash)  # senha original intacta


def test_change_password_barrado_antes_de_completar_cadastro(db):
    """change-password SEM senha anterior burlaria a trava (quem tem o PIN
    definia a própria senha sem passar pela finalização) — por isso o endpoint
    fica fora da lista liberada para pré-cadastro incompleto."""
    _precadastro()
    token = _pin_login(APIClient()).json()["access"]
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    r = client.post(
        "/api/customer/me/change-password",
        {"new_password": "minsena123", "new_password_confirm": "minsena123"},
        format="json",
    )
    assert r.status_code == 403
    assert r.json()["code"] == "registration_required"


# ── Trava de pré-cadastro (conta sem senha não usa o app) ─────────────────────

def _auth(token):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


def test_precadastro_incompleto_fica_travado_fora_do_fluxo_de_finalizacao(db):
    _precadastro()
    token = _pin_login(APIClient()).json()["access"]
    client = _auth(token)
    # Rotas do app: bloqueadas.
    for path in ("/api/customer/dashboard", "/api/customer/vehicles", "/api/customer/history"):
        assert client.get(path).status_code == 403, path
    # Fluxo de finalização + leitura do próprio perfil + logout: liberados.
    assert client.get("/api/customer/me").status_code == 200
    assert client.post("/api/customer/auth/logout").status_code == 200


def test_conta_com_senha_nao_sofre_a_trava(db):
    c = Customer.objects.create(
        name="Maria", email="maria3@x.com", cpf=DOC,
        pwhash=make_password("senha12345"), pin_hash=make_password(PIN),
    )
    token = _pin_login(APIClient()).json()["access"]
    client = _auth(token)
    assert client.get("/api/customer/dashboard").status_code == 200
    c.refresh_from_db()
    assert c.pin_hash  # conta com senha não perde o PIN por completar nada


def test_services_busca_por_documento_e_promocao(db):
    c = _precadastro()
    achados = services.get_customers_by_document("111.444.777-35")
    assert [a["id"] for a in achados] == [str(c.id)]
    assert services.promover_para_app(str(c.id)) is True
    assert services.promover_para_app(str(c.id)) is False  # idempotente
