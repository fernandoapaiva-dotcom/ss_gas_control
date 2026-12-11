from fastapi import FastAPI, Request, HTTPException, Depends, UploadFile, File, Form, BackgroundTasks
from sqlalchemy import create_engine, and_, or_
from sqlalchemy.orm import sessionmaker, Session
from models import Base, Usuario, Cliente, Entrega, CilindroAplicado, Gas, ClienteEndereco
from storage import upload_file_to_drive, upload_temp_file_to_drive, delete_file_from_drive, get_drive_service, get_google_config, CONFIG_PATH
from auth import get_current_user, role_required
from fastapi.middleware.cors import CORSMiddleware
import os
import json
import math
import io
import asyncio
import urllib.request
import httpx
import base64
from datetime import datetime, timezone
from typing import List, Optional
from supabase import create_client, Client
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, StreamingResponse, RedirectResponse
import urllib.parse
from PIL import Image

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# --- Evolution API CONFIG ---
EVOLUTION_API_URL = os.getenv("EVOLUTION_API_URL")
EVOLUTION_API_KEY = os.getenv("EVOLUTION_API_KEY")
EVOLUTION_API_INSTANCE = os.getenv("EVOLUTION_API_INSTANCE", "servsolda")


def get_evolution_config():
    url = (EVOLUTION_API_URL or os.getenv("EVOLUTION_API_URL") or "").strip()
    key = (EVOLUTION_API_KEY or os.getenv("EVOLUTION_API_KEY") or "").strip()
    instance = (EVOLUTION_API_INSTANCE or os.getenv("EVOLUTION_API_INSTANCE") or "servsolda").strip()
    return url, key, instance


def get_evolution_candidate_urls(configured_url: Optional[str] = None) -> list:
    raw = (configured_url if configured_url is not None else (EVOLUTION_API_URL or os.getenv("EVOLUTION_API_URL") or "")).strip().rstrip("/")
    in_docker = os.path.exists("/.dockerenv")
    candidates = []

    if raw:
        candidates.append(raw)
        lower_raw = raw.lower()
        points_to_local = any(host in lower_raw for host in ("localhost", "127.0.0.1", "0.0.0.0"))
        uses_host_port = ":8090" in lower_raw
        if in_docker and (points_to_local or uses_host_port):
            candidates.extend(["http://evolution:8080", "http://evolution_api:8080"])
        elif points_to_local and uses_host_port:
            # Permite fallback caso a variável .env tenha sido copiada com localhost/8090 em rede Docker
            candidates.extend(["http://evolution:8080", "http://evolution_api:8080"])
    elif in_docker:
        candidates.extend(["http://evolution:8080", "http://evolution_api:8080"])

    return list(dict.fromkeys([c for c in candidates if c]))


async def evolution_request(client: httpx.AsyncClient, method: str, path: str, **kwargs) -> httpx.Response:
    configured_url, _, _ = get_evolution_config()
    candidates = get_evolution_candidate_urls(configured_url)
    if not candidates:
        raise httpx.ConnectError("EVOLUTION_API_URL não configurada no .env")

    clean_path = path if path.startswith("/") else f"/{path}"
    last_err = None
    for base_url in candidates:
        target_url = f"{base_url}{clean_path}"
        try:
            return await client.request(method, target_url, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            last_err = e
            print(f"[WHATSAPP] Falha ao conectar em {target_url}: {e}")

    raise httpx.ConnectError(
        f"Não foi possível conectar à Evolution API ({', '.join(candidates)}). "
        f"Verifique se o container 'evolution_api' está ativo e acessível. Detalhe: {last_err}"
    )


def _extract_qr_base64(data: dict) -> Optional[str]:
    if not isinstance(data, dict):
        return None
    qr_raw = data.get("base64")
    if not qr_raw and isinstance(data.get("qrcode"), dict):
        qr_raw = data["qrcode"].get("base64")
    if not qr_raw or not isinstance(qr_raw, str):
        return None
    qr_raw = qr_raw.strip()
    if not qr_raw:
        return None
    if not qr_raw.startswith("data:image"):
        return f"data:image/png;base64,{qr_raw}"
    return qr_raw

def get_phone_variants(phone: str) -> list:
    raw = "".join(filter(str.isdigit, str(phone))).lstrip("0")
    if not raw:
        return []

    # Trata caso de número com código do país (55)
    if raw.startswith("55"):
        # Se veio com zero após 55 (ex: 55061999998888)
        if len(raw) > 12 and raw[2] == "0":
            raw = "55" + raw[3:]
    elif len(raw) in (10, 11):
        raw = f"55{raw}"

    variants = [raw]

    # Se for número brasileiro com 55 + DDD (2 dígitos)
    if raw.startswith("55") and len(raw) in (12, 13):
        ddd = raw[2:4]
        subscriber = raw[4:]
        if len(subscriber) == 9 and subscriber.startswith("9"):
            # Variante sem o nono dígito (comum em contas antigas do WhatsApp / Baileys)
            variants.append(f"55{ddd}{subscriber[1:]}")
        elif len(subscriber) == 8:
            # Variante com o nono dígito adicionado
            variants.append(f"55{ddd}9{subscriber}")

    return list(dict.fromkeys(variants))

async def send_whatsapp_receipt_background(
    phone_number: str,
    nome_cliente: str,
    numero_documento: str,
    cilindros: list,
    fotos: list,
    nome_operador: str = "Motorista"
):
    evo_url, evo_key, evo_instance = get_evolution_config()
    if not get_evolution_candidate_urls(evo_url) or not evo_key:
        print("[WHATSAPP] Credenciais da Evolution API não encontradas no .env")
        return

    phone_variants = get_phone_variants(phone_number)
    if not phone_variants:
        print(f"[WHATSAPP] Número de telefone inválido: '{phone_number}'")
        return

    primary_phone = phone_variants[0]
    print(f"[WHATSAPP] Iniciando envio autônomo para {primary_phone} (variantes: {phone_variants})...")

    # 1. Constrói a mensagem em texto formatado
    import datetime
    items_text = ""
    
    # Open db connection to fetch gas validity years
    db = SessionLocal()
    try:
        for c in cilindros:
            obs_val = c.get('obs') or c.get('observacao')
            if obs_val and obs_val.strip() not in ("", "-", "S/N", "obs", "Observação..."):
                obs_text = f" (Obs: {obs_val.strip()})"
            else:
                obs_text = ""
                
            marca = c.get('marca')
            marca_text = f" - Marca: {marca}" if marca else ""
            
            validade_str = c.get('validade') or c.get('data_validade')
            validade_info = ""
            if validade_str and validade_str != "-":
                try:
                    hoje = datetime.date.today()
                    
                    # Query db for gas validity
                    tipo_gas = c.get('tipo_gas') or c.get('gas') or ''
                    db_item = db.query(Gas).filter(Gas.nome.ilike(tipo_gas)).first()
                    anos_adicionais = db_item.validade_anos if db_item else 10
                    
                    # Tratar YYYY-MM (nativo do input month)
                    if len(validade_str) == 7:
                        ano, mes = validade_str.split("-")
                        mes = int(mes)
                        ano = int(ano) + anos_adicionais
                        import calendar
                        ultimo_dia = calendar.monthrange(ano, mes)[1]
                        val_date = datetime.date(ano, mes, ultimo_dia)
                        dias = (val_date - hoje).days
                        val_br = f"{mes:02d}/{ano}"
                        
                        if dias > 0:
                            validade_info = f"\n  Vence em: {val_br} (faltam {dias} dias)"
                        elif dias == 0:
                            validade_info = f"\n  Vence em: {val_br} (vence neste mês!)"
                        else:
                            validade_info = f"\n  Vence em: {val_br} (vencido há {abs(dias)} dias)"
                    # Tratar YYYY-MM-DD
                    elif len(validade_str) == 10:
                        ano, mes, dia = validade_str.split("-")
                        ano = int(ano) + anos_adicionais
                        val_date = datetime.date(ano, int(mes), int(dia))
                        dias = (val_date - hoje).days
                        val_br = val_date.strftime("%d/%m/%Y")
                        
                        if dias > 0:
                            validade_info = f"\n  Vence em: {val_br} (faltam {dias} dias)"
                        elif dias == 0:
                            validade_info = f"\n  Vence em: {val_br} (vence hoje!)"
                        else:
                            validade_info = f"\n  Vence em: {val_br} (vencido há {abs(dias)} dias)"
                    else:
                        validade_info = f"\n  Vence em: {validade_str}"
                except Exception as val_err:
                    print(f"[WHATSAPP] Erro ao calcular validade {validade_str}: {val_err}")
                    validade_info = f"\n  Vence em: {validade_str}"
    
            items_text += f"* {c.get('qtd', c.get('quantidade', 1))}x {c.get('tipo_gas') or c.get('gas')} {c.get('tamanho_gas') or c.get('tam')}{marca_text}{obs_text}{validade_info}\n"
    finally:
        db.close()

    # Constrói a mensagem principal em texto
    message = (
        f"*Servsolda - Confirmação de Entrega* 🚚\n\n"
        f"Confirmamos a entrega de gás realizada hoje:\n\n"
        f"🏢 Cliente: {nome_cliente or 'Cliente Novo'}\n"
        f"📄 Nota Fiscal / Documento: {numero_documento or 'S/N'}\n"
        f"👤 Operador: {nome_operador}\n\n"
        f"📦 Itens Entregues:\n{items_text}\n"
        f"Muito obrigado pela parceria!"
    )

    headers = {
        "apikey": evo_key,
        "Content-Type": "application/json"
    }

    async with httpx.AsyncClient(timeout=30.0) as client:
        # A. Envia a mensagem de texto principal
        sent_phone = None
        for p in phone_variants:
            try:
                payload_text = {
                    "number": p,
                    "text": message,
                    "textMessage": {
                        "text": message
                    },
                    "delay": 1200,
                    "options": {
                        "delay": 1200,
                        "presence": "composing"
                    }
                }
                res = await evolution_request(
                    client, "POST", f"/message/sendText/{evo_instance}",
                    headers=headers, json=payload_text
                )
                print(f"[WHATSAPP] Resposta do envio de texto ({p}): {res.status_code} - {res.text}")
                if res.status_code in (200, 201):
                    sent_phone = p
                    break
            except Exception as e:
                print(f"[WHATSAPP] Erro ao enviar mensagem de texto para {p}: {e}")

        target_phone = sent_phone or primary_phone

        # B. Envia as fotos em anexo
        if fotos and len(fotos) > 0:
            for idx, photo_url in enumerate(fotos):
                try:
                    # Extrai o file_id da URL da foto
                    file_id = ""
                    if "/file/d/" in photo_url:
                        parts = photo_url.split("/file/d/")
                        if len(parts) > 1:
                            file_id = parts[1].split("/")[0].split("?")[0]
                    if not file_id and "id=" in photo_url:
                        file_id = photo_url.split("id=")[1].split("&")[0]

                    if not file_id:
                        print(f"[WHATSAPP] N\u00e3o foi poss\u00edvel extrair file_id da URL: {photo_url}")
                        continue

                    # Baixa a imagem do Google Drive
                    print(f"[WHATSAPP] Baixando imagem {file_id} do Drive para envio...")
                    try:
                        drive_service = get_drive_service()
                        request_obj = drive_service.files().get_media(fileId=file_id)
                        image_bytes = request_obj.execute()
                    except Exception as drive_err:
                        print(f"[WHATSAPP] Erro ao baixar imagem {file_id} do Drive: {drive_err}")
                        continue

                    # Comprime em mem\u00f3ria para reduzir o tamanho
                    try:
                        img_buf_in = io.BytesIO(image_bytes)
                        img_buf_out = io.BytesIO()
                        with Image.open(img_buf_in) as img:
                            if img.mode in ("RGBA", "P"):
                                img = img.convert("RGB")
                            img.thumbnail((800, 800), Image.Resampling.LANCZOS)
                            img.save(img_buf_out, format="JPEG", quality=70, optimize=True)
                        image_bytes = img_buf_out.getvalue()
                        print(f"[WHATSAPP] Imagem {file_id} comprimida: {len(image_bytes)} bytes")
                    except Exception as comp_err:
                        print(f"[WHATSAPP] Aviso: n\u00e3o foi poss\u00edvel comprimir imagem {file_id}: {comp_err}")

                    # CORRECAO DEFINITIVA: Evolution API v1.8.7 exige o wrapper 'mediaMessage'
                    # O payload correto usa { mediaMessage: { mediatype, caption, media, ... } }
                    encoded_string = base64.b64encode(image_bytes).decode('utf-8')

                    payload_media = {
                        "number": target_phone,
                        "mediatype": "image",
                        "mimetype": "image/jpeg",
                        "caption": f"Comprovante de Entrega - Foto {idx + 1}",
                        "media": encoded_string,
                        "fileName": f"comprovante_{idx + 1}.jpg",
                        "delay": 1200,
                        "options": {
                            "delay": 1200,
                            "presence": "composing"
                        },
                        "mediaMessage": {
                            "mediatype": "image",
                            "mimetype": "image/jpeg",
                            "caption": f"Comprovante de Entrega - Foto {idx + 1}",
                            "media": encoded_string,
                            "fileName": f"comprovante_{idx + 1}.jpg"
                        }
                    }
                    res_media = await evolution_request(
                        client, "POST", f"/message/sendMedia/{evo_instance}",
                        headers=headers, json=payload_media
                    )
                    print(f"[WHATSAPP] Resposta do envio da Foto {idx + 1} ({target_phone}): {res_media.status_code} - {res_media.text}")
                except Exception as e:
                    print(f"[WHATSAPP] Erro ao enviar anexo de foto {idx + 1}: {e}")

def compress_image_file(input_path: str, output_path: str, max_size=(1024, 1024), quality=75):
    try:
        with Image.open(input_path) as img:
            if img.mode in ("RGBA", "P"):
                img = img.convert("RGB")
            img.thumbnail(max_size, Image.Resampling.LANCZOS)
            img.save(output_path, "JPEG", quality=quality, optimize=True)
            print(f"[COMPRESSÃO] Imagem compactada com sucesso: {input_path} -> {output_path}")
            return True
    except Exception as e:
        print(f"[COMPRESSÃO] Erro ao compactar imagem {input_path}: {e}")
        return False

# Setup Database
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./test.db")
engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Create tables
Base.metadata.create_all(bind=engine)

# Seed default gases
db_seed = SessionLocal()
try:
    if db_seed.query(Gas).count() == 0:
        default_gases = [
            Gas(nome="Oxigênio", validade_anos=10),
            Gas(nome="Acetileno", validade_anos=5),
            Gas(nome="Argônio", validade_anos=10),
            Gas(nome="Nitrogênio", validade_anos=10),
            Gas(nome="Mistura", validade_anos=5),
            Gas(nome="CO2", validade_anos=5),
            Gas(nome="GLP", validade_anos=15)
        ]
        db_seed.add_all(default_gases)
        db_seed.commit()
except Exception as e:
    print(f"[SEED] Erro ao popular gases padrao: {e}")
finally:
    db_seed.close()

app = FastAPI()

# --- Supabase SSO ---
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")

if SUPABASE_URL and SUPABASE_ANON_KEY:
    supabase: Client = create_client(SUPABASE_URL, SUPABASE_ANON_KEY)
else:
    supabase = None

if SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY:
    supabase_admin: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)
else:
    supabase_admin = None

def get_all_supabase_users():
    if not supabase_admin:
        return []
    try:
        res = supabase_admin.auth.admin.list_users()
        if isinstance(res, list):
            return res
        if hasattr(res, "users") and isinstance(res.users, list):
            return res.users
        if hasattr(res, "data") and isinstance(res.data, list):
            return res.data
        return []
    except Exception as e:
        print(f"[SUPABASE ADMIN] Erro ao listar usuários: {e}")
        return []

@app.on_event("startup")
async def startup_event():
    if not supabase_admin:
        print("[SUPABASE ADMIN] Startup sync skipped: supabase_admin not configured.")
        return
    
    db = SessionLocal()
    try:
        print("[SUPABASE ADMIN] Verificando e auto-confirmando usuários locais no Supabase...")
        local_users = db.query(Usuario).all()
        if not local_users:
            print("[SUPABASE ADMIN] Nenhum usuário local para sincronizar.")
            return
            
        users = get_all_supabase_users()
        print(f"[SUPABASE ADMIN] Encontrados {len(users)} usuários no Supabase.")
        
        for local_u in local_users:
            email = local_u.usuario
            # Procura o usuário no Supabase (case-insensitive)
            found_user = None
            for u in users:
                if u.email.lower() == email.lower():
                    found_user = u
                    break
                    
            if found_user:
                # Se existe no Supabase, garante que está confirmado!
                try:
                    supabase_admin.auth.admin.update_user_by_id(found_user.id, {"email_confirm": True})
                    print(f"[SUPABASE ADMIN] Usuário {email} confirmado com sucesso!")
                except Exception as e:
                    print(f"[SUPABASE ADMIN] Erro ao confirmar usuário {email}: {e}")
            else:
                # Se NÃO existe no Supabase (mas existe no banco de dados local com senha em hash),
                # criamos ele com uma senha padrão ('mudar123') para ele conseguir logar ou resetar pelo painel.
                try:
                    new_user = supabase_admin.auth.admin.create_user({
                        "email": email,
                        "password": "mudar123",
                        "email_confirm": True
                    })
                    print(f"[SUPABASE ADMIN] Usuário {email} criado com sucesso com senha padrão 'mudar123'!")
                except Exception as e:
                    print(f"[SUPABASE ADMIN] Erro ao criar usuário {email} no Supabase: {e}")
    except Exception as err:
        print(f"[SUPABASE ADMIN] Erro geral na migração de inicialização: {err}")
    finally:
        db.close()


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# --- API ROUTES ---

@app.get("/api/proxy-image/{file_id}")
async def proxy_image(file_id: str):
    cache_dir = "temp/cache"
    os.makedirs(cache_dir, exist_ok=True)
    cache_path = os.path.join(cache_dir, f"{file_id}.jpg")
    
    if os.path.exists(cache_path):
        print(f"[RASTREIO] Imagem {file_id} recuperada instantaneamente do cache local!")
        return FileResponse(cache_path, media_type="image/jpeg")
        
    try:
        print(f"[RASTREIO] Baixando imagem {file_id} do Google Drive...")
        service = get_drive_service()
        request = service.files().get_media(fileId=file_id)
        file_bytes = request.execute()
        
        temp_original_path = os.path.join(cache_dir, f"temp_{file_id}.jpg")
        with open(temp_original_path, "wb") as f:
            f.write(file_bytes)
            
        success = compress_image_file(temp_original_path, cache_path)
        
        if os.path.exists(temp_original_path):
            os.remove(temp_original_path)
            
        if success and os.path.exists(cache_path):
            print(f"[RASTREIO] Imagem {file_id} compactada e salva no cache local.")
            return FileResponse(cache_path, media_type="image/jpeg")
        else:
            with open(cache_path, "wb") as f:
                f.write(file_bytes)
            return StreamingResponse(io.BytesIO(file_bytes), media_type="image/jpeg")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erro ao recuperar imagem do Drive: {str(e)}")

@app.get("/api/config")
async def get_config():
    return {"url": SUPABASE_URL, "key": SUPABASE_ANON_KEY}

@app.get("/api/usuarios/me")
async def get_current_user_details(db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    user = db.query(Usuario).filter(Usuario.id == current_user['id']).first()
    return user

@app.get("/api/clientes")
async def list_clientes(db: Session = Depends(get_db)):
    clientes = db.query(Cliente).all()
    return [{"cnpj": c.cnpj, "nome_razao": c.nome_razao, "telefone": c.telefone, "lat": c.lat, "lng": c.lng} for c in clientes]

@app.post("/api/clientes/localizacao")
async def update_cliente_localizacao(
    payload: dict,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    cnpj = payload.get("cnpj")
    lat = payload.get("lat")
    lng = payload.get("lng")
    
    if not cnpj:
        raise HTTPException(status_code=400, detail="CNPJ é obrigatório")
        
    cliente = db.query(Cliente).filter(Cliente.cnpj == cnpj).first()
    if not cliente:
        raise HTTPException(status_code=404, detail="Cliente não encontrado")
        
    cliente.lat = lat
    cliente.lng = lng
    db.commit()
    return {"status": "success", "lat": lat, "lng": lng}

# --- GEOLOCATION, REGION NAMING & CLUSTERING (1 KM RADIUS) ---

DF_REGIOES = [
    ('São Sebastião', -15.9078, -47.7725),
    ('Itapoã', -15.7483, -47.7770),
    ('Recanto das Emas', -15.9069, -48.0678),
    ('Paranoá', -15.7728, -47.7786),
    ('Ceilândia', -15.8203, -48.1130),
    ('Taguatinga', -15.8336, -48.0567),
    ('Samambaia', -15.8753, -48.0858),
    ('Águas Claras', -15.8399, -48.0261),
    ('Vicente Pires', -15.8042, -48.0286),
    ('Guará', -15.8242, -47.9806),
    ('Plano Piloto', -15.7942, -47.8822),
    ('Gama', -16.0174, -48.0631),
    ('Santa Maria', -16.0167, -47.9833),
    ('Riacho Fundo', -15.8828, -48.0178),
    ('Riacho Fundo II', -15.8972, -48.0461),
    ('Núcleo Bandeirante', -15.8722, -47.9686),
    ('Candangolândia', -15.8542, -47.9511),
    ('Sobradinho', -15.6534, -47.7944),
    ('Sobradinho II', -15.6297, -47.8083),
    ('Planaltina', -15.6247, -47.6542),
    ('Jardim Botânico', -15.8778, -47.8222),
    ('SIA', -15.8167, -47.9500),
    ('SCIA / Estrutural', -15.7833, -47.9833),
    ('Park Way', -15.8944, -47.9583),
    ('Cruzeiro / Sudoeste', -15.7958, -47.9308),
    ('Lago Sul', -15.8458, -47.8681),
    ('Lago Norte', -15.7333, -47.8667),
    ('Brazlândia', -15.6708, -48.2017),
    ('Valparaíso de Goiás', -16.0689, -47.9767),
    ('Luziânia', -16.2528, -47.9500),
    ('Águas Lindas', -15.7625, -48.2817),
    ('Novo Gama', -16.0583, -48.0417),
    ('Cidade Ocidental', -16.0767, -47.9250),
    ('Formosa', -15.5392, -47.3353),
]

def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2)**2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

def get_region_name(lat: float, lng: float, obs_hint: str = "") -> str:
    # 1. Verifica se na observação da entrega já veio o nome de alguma RA conhecida
    if obs_hint:
        obs_lower = obs_hint.lower()
        for r_name, _, _ in DF_REGIOES:
            if r_name.lower() in obs_lower:
                return r_name

    # 2. Tenta Nominatim OpenStreetMap (com timeout de 2s)
    try:
        url = f"https://nominatim.openstreetmap.org/reverse?lat={lat}&lon={lng}&format=json"
        req = urllib.request.Request(url, headers={"User-Agent": "SSGasControl/1.0"})
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            data = json.loads(resp.read().decode())
            addr = data.get("address", {})
            for k in ["city", "town", "suburb", "city_district", "neighbourhood"]:
                v = addr.get(k)
                if v and v.lower() not in ["distrito federal", "região centro-oeste", "brasil"]:
                    if v.lower() == "brasília":
                        continue
                    return v
            if addr.get("city"):
                return addr.get("city")
    except Exception:
        pass

    # 3. Fallback: RA mais próxima
    closest = min(DF_REGIOES, key=lambda x: haversine_km(lat, lng, x[1], x[2]))
    return closest[0]

@app.get("/api/clientes/{cnpj}/localizacoes")
async def get_cliente_localizacoes(cnpj: str, db: Session = Depends(get_db)):
    doc_limpo = ''.join(filter(str.isdigit, cnpj))
    cliente = None
    if doc_limpo:
        cliente = db.query(Cliente).filter(Cliente.cnpj == doc_limpo).first()
    if not cliente:
        cliente = db.query(Cliente).filter(Cliente.nome_razao.ilike(f"%{cnpj.strip()}%")).first()

    if not cliente:
        raise HTTPException(status_code=404, detail="Cliente não encontrado")

    # Busca todas as entregas do cliente que possuem coordenadas GPS válidas
    entregas_query = db.query(Entrega).filter(
        (Entrega.fk_cliente == cliente.cnpj) |
        (Entrega.nome_cliente.ilike(cliente.nome_razao))
    )
    entregas = entregas_query.order_by(Entrega.data_entrega.desc()).all()

    delivs_gps = []
    for e in entregas:
        if e.lat and e.lng:
            try:
                lat_f = float(str(e.lat).strip())
                lng_f = float(str(e.lng).strip())
            except (ValueError, TypeError):
                continue

            operador_db = db.query(Usuario).filter(Usuario.id == e.fk_motorista).first() if e.fk_motorista else None
            nome_operador = operador_db.nome if operador_db else "Motorista"

            itens = [
                {
                    "gas": c.tipo_gas,
                    "tam": c.tamanho_gas,
                    "qtd": c.quantidade,
                    "marca": c.marca,
                    "obs": c.observacao
                }
                for c in e.cilindros
            ]

            obs_txt = " ".join([c.observacao or "" for c in e.cilindros if c.observacao])

            delivs_gps.append({
                "entrega_id": e.id,
                "data_entrega": e.data_entrega.strftime("%d/%m/%Y %H:%M") if e.data_entrega else None,
                "data_dt": e.data_entrega or datetime.utcnow(),
                "data_iso": e.data_entrega.isoformat() if e.data_entrega else None,
                "numero_documento": e.numero_documento or "S/N",
                "operador": nome_operador,
                "lat": lat_f,
                "lng": lng_f,
                "itens": itens,
                "obs": obs_txt,
                "fotos": [f for f in (e.fotos_urls.split(",") if e.fotos_urls else []) if f.strip()]
            })

    # Consulta endereços já cadastrados/salvos no banco para o cliente
    db_enderecos = db.query(ClienteEndereco).filter(ClienteEndereco.fk_cliente == cliente.cnpj).all()

    # Se não houver nenhum endereço salvo e tivermos entregas com GPS, agrupamos automaticamente por raio (1.0 km)
    if not db_enderecos and delivs_gps:
        clusters = []
        for d in delivs_gps:
            reg = get_region_name(d["lat"], d["lng"], d["obs"])
            matched = None
            for c in clusters:
                dist = haversine_km(d["lat"], d["lng"], c["lat"], c["lng"])
                # Agrupa se estiver no raio de 1 km OU até 2 km se for a mesma região
                if dist <= 1.0 or (dist <= 2.0 and c["regiao"] == reg):
                    matched = c
                    break
            if matched:
                matched["entregas"].append(d)
                matched["total"] += 1
                if d["data_dt"] > matched["ultima_dt"]:
                    matched["ultima_dt"] = d["data_dt"]
            else:
                clusters.append({
                    "nome": f"Endereço {reg}",
                    "regiao": reg,
                    "lat": d["lat"],
                    "lng": d["lng"],
                    "raio_km": 1.0,
                    "total": 1,
                    "ultima_dt": d["data_dt"],
                    "entregas": [d]
                })

        # Salva os novos clusters no banco de dados como endereços permanentes
        for idx, c in enumerate(clusters):
            is_prim = 1 if idx == 0 else 0
            novo_end = ClienteEndereco(
                fk_cliente=cliente.cnpj,
                nome=c["nome"],
                regiao=c["regiao"],
                lat=c["lat"],
                lng=c["lng"],
                raio_km=c["raio_km"],
                is_principal=is_prim,
                total_entregas=c["total"],
                ultima_entrega=c["ultima_dt"]
            )
            db.add(novo_end)
            if is_prim and not cliente.lat:
                cliente.lat = str(c["lat"])
                cliente.lng = str(c["lng"])
        db.commit()
        db_enderecos = db.query(ClienteEndereco).filter(ClienteEndereco.fk_cliente == cliente.cnpj).all()

    # Se temos endereços no banco, associamos as entregas a cada endereço correspondente
    enderecos_res = []

    for end in db_enderecos:
        matching_delivs = []
        for d in delivs_gps:
            dist = haversine_km(d["lat"], d["lng"], end.lat, end.lng)
            if dist <= (end.raio_km or 1.0):
                matching_delivs.append(d)

        # Atualiza métricas se mudaram
        if len(matching_delivs) > 0:
            end.total_entregas = len(matching_delivs)
            end.ultima_entrega = max([x["data_dt"] for x in matching_delivs])

        ultima_data_str = end.ultima_entrega.strftime("%d/%m/%Y %H:%M") if end.ultima_entrega else None

        enderecos_res.append({
            "id": end.id,
            "nome": end.nome,
            "regiao": end.regiao,
            "lat": end.lat,
            "lng": end.lng,
            "raio_km": end.raio_km or 1.0,
            "is_principal": bool(end.is_principal),
            "total_entregas": len(matching_delivs) if matching_delivs else (end.total_entregas or 0),
            "ultima_entrega": ultima_data_str,
            "entregas": [
                {k: v for k, v in d.items() if k != "data_dt"}
                for d in matching_delivs
            ]
        })

    # Verifica se há entregas que não caíram em nenhum endereço existente (fora do raio de 1 km)
    assigned_ids = set()
    for end_obj in enderecos_res:
        for d in end_obj["entregas"]:
            assigned_ids.add(d["entrega_id"])

    novos_adicionados = False
    for d in delivs_gps:
        if d["entrega_id"] not in assigned_ids:
            # Novo local de entrega encontrado! Cria um novo endereço
            reg = get_region_name(d["lat"], d["lng"], d["obs"])
            novo_end = ClienteEndereco(
                fk_cliente=cliente.cnpj,
                nome=f"Endereço {reg}",
                regiao=reg,
                lat=d["lat"],
                lng=d["lng"],
                raio_km=1.0,
                is_principal=0,
                total_entregas=1,
                ultima_entrega=d["data_dt"]
            )
            db.add(novo_end)
            novos_adicionados = True

    if novos_adicionados:
        db.commit()
        # Recarrega a lista
        db_enderecos = db.query(ClienteEndereco).filter(ClienteEndereco.fk_cliente == cliente.cnpj).all()
        enderecos_res = []
        for end in db_enderecos:
            matching_delivs = [
                d for d in delivs_gps
                if haversine_km(d["lat"], d["lng"], end.lat, end.lng) <= (end.raio_km or 1.0)
            ]
            ultima_data_str = end.ultima_entrega.strftime("%d/%m/%Y %H:%M") if end.ultima_entrega else None
            enderecos_res.append({
                "id": end.id,
                "nome": end.nome,
                "regiao": end.regiao,
                "lat": end.lat,
                "lng": end.lng,
                "raio_km": end.raio_km or 1.0,
                "is_principal": bool(end.is_principal),
                "total_entregas": len(matching_delivs),
                "ultima_entrega": ultima_data_str,
                "entregas": [
                    {k: v for k, v in d.items() if k != "data_dt"}
                    for d in matching_delivs
                ]
            })

    # Garante que ao menos um seja principal se houver endereço
    if enderecos_res and not any(e["is_principal"] for e in enderecos_res):
        enderecos_res[0]["is_principal"] = True
        first_db = db.query(ClienteEndereco).filter(ClienteEndereco.id == enderecos_res[0]["id"]).first()
        if first_db:
            first_db.is_principal = 1
            cliente.lat = str(first_db.lat)
            cliente.lng = str(first_db.lng)
            db.commit()

    cliente_lat = None
    cliente_lng = None
    if cliente.lat and cliente.lng:
        try:
            cliente_lat = float(str(cliente.lat).strip())
            cliente_lng = float(str(cliente.lng).strip())
        except:
            pass

    return {
        "status": "success",
        "cliente": {
            "cnpj": cliente.cnpj,
            "nome_razao": cliente.nome_razao.upper(),
            "telefone": cliente.telefone,
            "lat": cliente_lat,
            "lng": cliente_lng
        },
        "total_enderecos": len(enderecos_res),
        "total_entregas_com_gps": len(delivs_gps),
        "enderecos": enderecos_res
    }

@app.put("/api/clientes/{cnpj}/enderecos/{endereco_id}")
async def update_cliente_endereco(
    cnpj: str,
    endereco_id: int,
    payload: dict,
    db: Session = Depends(get_db)
):
    doc_limpo = ''.join(filter(str.isdigit, cnpj))
    end = db.query(ClienteEndereco).filter(
        ClienteEndereco.id == endereco_id,
        ClienteEndereco.fk_cliente == (doc_limpo or cnpj)
    ).first()
    if not end:
        raise HTTPException(status_code=404, detail="Endereço não encontrado")

    novo_nome = payload.get("nome")
    if novo_nome and novo_nome.strip():
        end.nome = novo_nome.strip()

    if "raio_km" in payload and payload["raio_km"]:
        try:
            end.raio_km = float(payload["raio_km"])
        except ValueError:
            pass

    db.commit()
    return {"status": "success", "id": end.id, "nome": end.nome, "raio_km": end.raio_km}

@app.post("/api/clientes/{cnpj}/enderecos/{endereco_id}/principal")
async def set_cliente_endereco_principal(
    cnpj: str,
    endereco_id: int,
    db: Session = Depends(get_db)
):
    doc_limpo = ''.join(filter(str.isdigit, cnpj))
    cliente = db.query(Cliente).filter(Cliente.cnpj == (doc_limpo or cnpj)).first()
    if not cliente:
        raise HTTPException(status_code=404, detail="Cliente não encontrado")

    # Zera is_principal para todos os endereços desse cliente
    db.query(ClienteEndereco).filter(ClienteEndereco.fk_cliente == cliente.cnpj).update({"is_principal": 0})

    # Marca o selecionado
    end = db.query(ClienteEndereco).filter(ClienteEndereco.id == endereco_id).first()
    if not end:
        raise HTTPException(status_code=404, detail="Endereço não encontrado")

    end.is_principal = 1
    cliente.lat = str(end.lat)
    cliente.lng = str(end.lng)
    db.commit()
    return {"status": "success", "id": end.id, "nome": end.nome, "lat": end.lat, "lng": end.lng}

@app.delete("/api/clientes/{cnpj}/enderecos/{endereco_id}")
async def delete_cliente_endereco(
    cnpj: str,
    endereco_id: int,
    db: Session = Depends(get_db)
):
    doc_limpo = ''.join(filter(str.isdigit, cnpj))
    end = db.query(ClienteEndereco).filter(
        ClienteEndereco.id == endereco_id,
        ClienteEndereco.fk_cliente == (doc_limpo or cnpj)
    ).first()
    if not end:
        raise HTTPException(status_code=404, detail="Endereço não encontrado")

    db.delete(end)
    db.commit()
    return {"status": "success"}

# --- USER CRUD (ADMIN ONLY) ---

@app.get("/api/admin/usuarios")
async def list_usuarios(
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    if current_user.get("nivel_acesso") != "adm":
        raise HTTPException(status_code=403, detail="Acesso negado")
    usuarios = db.query(Usuario).all()
    return [{"id": u.id, "nome": u.nome, "usuario": u.usuario, "nivel_acesso": u.nivel_acesso} for u in usuarios]

@app.post("/api/admin/usuarios")
async def create_usuario(
    payload: dict,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    if current_user.get("nivel_acesso") != "adm":
        raise HTTPException(status_code=403, detail="Acesso negado")
        
    nome = payload.get("nome")
    email = payload.get("usuario")
    senha = payload.get("senha")
    nivel = payload.get("nivel_acesso", "usuario")
    
    if not nome or not email or not senha:
        raise HTTPException(status_code=400, detail="Nome, e-mail e senha são obrigatórios")
        
    existing = db.query(Usuario).filter(Usuario.usuario == email).first()
    if existing:
        raise HTTPException(status_code=400, detail="Usuário já cadastrado com este e-mail")
        
    # Tenta cadastrar no Supabase Auth se o admin client estiver disponível
    if supabase_admin:
        try:
            print(f"[SUPABASE ADMIN] Verificando existência de {email} no Supabase...")
            users = get_all_supabase_users()
            supabase_user = None
            for u in users:
                if u.email.lower() == email.lower():
                    supabase_user = u
                    break
            
            if not supabase_user:
                print(f"[SUPABASE ADMIN] Criando usuário {email} no Supabase...")
                supabase_admin.auth.admin.create_user({
                    "email": email,
                    "password": senha,
                    "email_confirm": True
                })
                print(f"[SUPABASE ADMIN] Usuário {email} criado e confirmado no Supabase.")
            else:
                print(f"[SUPABASE ADMIN] Usuário {email} já existia no Supabase. Atualizando senha...")
                supabase_admin.auth.admin.update_user_by_id(
                    supabase_user.id,
                    {"password": senha, "email_confirm": True}
                )
        except Exception as sb_err:
            print(f"[SUPABASE ADMIN] Erro ao sincronizar com Supabase: {sb_err}")
            # Não falha o cadastro local, mas registra o log
            
    import hashlib
    senha_hash = hashlib.sha256(senha.encode()).hexdigest()
    
    novo_usuario = Usuario(
        nome=nome,
        usuario=email,
        senha_hash=senha_hash,
        nivel_acesso=nivel
    )
    db.add(novo_usuario)
    db.commit()
    db.refresh(novo_usuario)
    return {"status": "success", "id": novo_usuario.id}

@app.put("/api/admin/usuarios/{user_id}")
async def update_usuario(
    user_id: int,
    payload: dict,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    if current_user.get("nivel_acesso") != "adm":
        raise HTTPException(status_code=403, detail="Acesso negado")
        
    usuario_db = db.query(Usuario).filter(Usuario.id == user_id).first()
    if not usuario_db:
        raise HTTPException(status_code=404, detail="Usuário não encontrado")
        
    nome = payload.get("nome")
    email = payload.get("usuario")
    senha = payload.get("senha")
    nivel = payload.get("nivel_acesso")
    
    if nome:
        usuario_db.nome = nome
    if email:
        usuario_db.usuario = email
    if nivel:
        usuario_db.nivel_acesso = nivel
        
    if senha:
        import hashlib
        usuario_db.senha_hash = hashlib.sha256(senha.encode()).hexdigest()
        
        # Sincroniza a nova senha com o Supabase Auth
        if supabase_admin:
            try:
                print(f"[SUPABASE ADMIN] Atualizando senha do usuário {usuario_db.usuario} no Supabase...")
                users = get_all_supabase_users()
                for u in users:
                    if u.email.lower() == usuario_db.usuario.lower():
                        supabase_admin.auth.admin.update_user_by_id(
                            u.id,
                            {"password": senha, "email_confirm": True}
                        )
                        print(f"[SUPABASE ADMIN] Senha do usuário {usuario_db.usuario} atualizada no Supabase com sucesso.")
                        break
            except Exception as sb_err:
                print(f"[SUPABASE ADMIN] Erro ao sincronizar nova senha com Supabase: {sb_err}")
        
    db.commit()
    return {"status": "success"}

@app.delete("/api/admin/usuarios/{user_id}")
async def delete_usuario(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    if current_user.get("nivel_acesso") != "adm":
        raise HTTPException(status_code=403, detail="Acesso negado")
        
    usuario_db = db.query(Usuario).filter(Usuario.id == user_id).first()
    if not usuario_db:
        raise HTTPException(status_code=404, detail="Usuário não encontrado")
        
    # Deleta o usuário do Supabase Auth
    if supabase_admin:
        try:
            print(f"[SUPABASE ADMIN] Removendo usuário {usuario_db.usuario} do Supabase...")
            users = get_all_supabase_users()
            for u in users:
                if u.email.lower() == usuario_db.usuario.lower():
                    supabase_admin.auth.admin.delete_user(u.id)
                    print(f"[SUPABASE ADMIN] Usuário {usuario_db.usuario} removido do Supabase com sucesso.")
                    break
        except Exception as sb_err:
            print(f"[SUPABASE ADMIN] Erro ao remover usuário do Supabase: {sb_err}")
            
    db.delete(usuario_db)
    db.commit()
    return {"status": "success"}

@app.get("/api/marcas")
def get_marcas(db: Session = Depends(get_db)):
    marcas = db.query(CilindroAplicado.marca).filter(CilindroAplicado.marca != None, CilindroAplicado.marca != "").distinct().all()
    lista = [m[0] for m in marcas]
    defaults = ["White Martins", "IBG", "Air Liquide", "Messer"]
    return list(set(lista + defaults))

# --- CRUD GASES ---
@app.get("/api/gases")
def list_gases(db: Session = Depends(get_db)):
    return db.query(Gas).order_by(Gas.nome).all()

@app.post("/api/gases")
async def create_gas(request: Request, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    if current_user.get("nivel_acesso") != "adm":
        raise HTTPException(status_code=403, detail="Acesso negado")
        
    payload = await request.json()
    nome = payload.get("nome")
    validade_anos = payload.get("validade_anos")
    if not nome or not validade_anos:
        raise HTTPException(status_code=400, detail="Nome e validade_anos são obrigatórios")
    try:
        validade_anos = int(validade_anos)
    except ValueError:
        raise HTTPException(status_code=400, detail="Validade deve ser um número inteiro")
    
    existing = db.query(Gas).filter(Gas.nome.ilike(nome)).first()
    if existing:
        raise HTTPException(status_code=400, detail="Gás com este nome já cadastrado")
    gas = Gas(nome=nome, validade_anos=validade_anos)
    db.add(gas)
    db.commit()
    db.refresh(gas)
    return gas

@app.put("/api/gases/{gas_id}")
async def update_gas(gas_id: int, request: Request, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    if current_user.get("nivel_acesso") != "adm":
        raise HTTPException(status_code=403, detail="Acesso negado")
        
    gas = db.query(Gas).filter(Gas.id == gas_id).first()
    if not gas:
        raise HTTPException(status_code=404, detail="Gás não encontrado")
    
    payload = await request.json()
    nome = payload.get("nome")
    validade_anos = payload.get("validade_anos")
    if not nome or not validade_anos:
        raise HTTPException(status_code=400, detail="Nome e validade_anos são obrigatórios")
    try:
        validade_anos = int(validade_anos)
    except ValueError:
        raise HTTPException(status_code=400, detail="Validade deve ser um número inteiro")
        
    existing = db.query(Gas).filter(Gas.nome.ilike(nome), Gas.id != gas_id).first()
    if existing:
        raise HTTPException(status_code=400, detail="Gás com este nome já cadastrado")
    gas.nome = nome
    gas.validade_anos = validade_anos
    db.commit()
    db.refresh(gas)
    return gas

@app.delete("/api/gases/{gas_id}")
def delete_gas(gas_id: int, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    if current_user.get("nivel_acesso") != "adm":
        raise HTTPException(status_code=403, detail="Acesso negado")
        
    gas = db.query(Gas).filter(Gas.id == gas_id).first()
    if not gas:
        raise HTTPException(status_code=404, detail="Gás não encontrado")
    db.delete(gas)
    db.commit()
    return {"status": "success"}




@app.get("/api/busca-cliente")
async def busca_cliente(term: Optional[str] = None, db: Session = Depends(get_db)):
    if not term:
        return {"status": "error", "message": "Termo é obrigatório"}
    doc_limpo = ''.join(filter(str.isdigit, term))
    cliente = None
    if doc_limpo:
        cliente = db.query(Cliente).filter(Cliente.cnpj == doc_limpo).first()
    if not cliente and len(term.strip()) >= 2:
        cliente = db.query(Cliente).filter(Cliente.nome_razao.ilike(f"%{term.strip()}%")).first()
    if cliente:
        return {
            "status": "success",
            "cnpj": cliente.cnpj,
            "nome_razao": cliente.nome_razao.upper(),
            "telefone": cliente.telefone
        }
    return {"status": "not_found"}

@app.get("/api/cnpj/{documento}")
async def focus_cnpj(documento: str, db: Session = Depends(get_db)):
    print(f"[RASTREIO] Buscando CNPJ: {documento}")
    doc_limpo = ''.join(filter(str.isdigit, documento))
    cliente = None
    if doc_limpo:
        cliente = db.query(Cliente).filter(Cliente.cnpj == doc_limpo).first()
    if not cliente and len(documento.strip()) >= 3:
        cliente = db.query(Cliente).filter(Cliente.nome_razao.ilike(f"%{documento.strip()}%")).first()

    if cliente:
        return {"cnpj": cliente.cnpj or doc_limpo, "nome_razao": cliente.nome_razao.upper(), "telefone": cliente.telefone, "fonte": "local"}

    if len(doc_limpo) == 14:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "application/json"
        }
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True, headers=headers) as client:
            # 1. BrasilAPI
            try:
                response = await client.get(f"https://brasilapi.com.br/api/cnpj/v1/{doc_limpo}")
                if response.status_code == 200:
                    data = response.json()
                    razao = data.get("razao_social") or data.get("nome_fantasia")
                    if razao:
                        return {"cnpj": doc_limpo, "nome_razao": razao, "telefone": None, "fonte": "externa"}
            except Exception as e:
                print(f"[RASTREIO] Erro BrasilAPI: {str(e)}")

            # 2. CNPJ.ws
            try:
                response = await client.get(f"https://publica.cnpj.ws/cnpj/{doc_limpo}")
                if response.status_code == 200:
                    data = response.json()
                    razao = data.get("razao_social") or (data.get("estabelecimento", {}).get("nome_fantasia"))
                    if razao:
                        return {"cnpj": doc_limpo, "nome_razao": razao, "telefone": None, "fonte": "externa"}
            except Exception as e:
                print(f"[RASTREIO] Erro CNPJ.ws: {str(e)}")

            # 3. MinhaReceita
            try:
                response = await client.get(f"https://minhareceita.org/{doc_limpo}")
                if response.status_code == 200:
                    data = response.json()
                    razao = data.get("razao_social") or data.get("nome_fantasia")
                    if razao:
                        return {"cnpj": doc_limpo, "nome_razao": razao, "telefone": None, "fonte": "externa"}
            except Exception as e:
                print(f"[RASTREIO] Erro MinhaReceita: {str(e)}")

            # 4. ReceitaWS
            try:
                response = await client.get(f"https://receitaws.com.br/v1/cnpj/{doc_limpo}")
                if response.status_code == 200:
                    data = response.json()
                    if data.get("status") != "ERROR":
                        razao = data.get("nome") or data.get("fantasia")
                        if razao:
                            return {"cnpj": doc_limpo, "nome_razao": razao, "telefone": None, "fonte": "externa"}
            except Exception as e:
                print(f"[RASTREIO] Erro ReceitaWS: {str(e)}")

    raise HTTPException(status_code=404, detail="Não encontrado")

@app.post("/api/entregas")
async def create_entrega(
    payload: dict,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    print(f"\n--- [RASTREIO] NOVA REQUISIÇÃO RECEBIDA (JSON) ---")
    raw_cnpj = payload.get('cnpj') or ''
    cnpj = ''.join(filter(str.isdigit, str(raw_cnpj)))
    raw_nome = payload.get('nome_cliente') or 'CLIENTE NOVO'
    nome_cliente = raw_nome.strip().upper()
    numero_documento = payload.get('numero_documento')
    data_entrega_str = payload.get('data_entrega')
    tipo_entrega = payload.get('tipo_entrega')
    cilindros_data = payload.get('cilindros', [])
    fotos_pre_carregadas = payload.get('fotos_pre_carregadas', [])
    
    raw_phone = payload.get('whatsapp_phone') or ''
    whatsapp_phone = ''.join(filter(str.isdigit, str(raw_phone)))

    cliente = None
    if cnpj:
        cliente = db.query(Cliente).filter(Cliente.cnpj == cnpj).first()
    if not cliente and nome_cliente:
        cliente = db.query(Cliente).filter(Cliente.nome_razao.ilike(nome_cliente)).first()

    if not cliente:
        cliente = Cliente(
            cnpj=cnpj or None,
            nome_razao=nome_cliente,
            telefone=whatsapp_phone or None,
            lat=payload.get('lat'),
            lng=payload.get('lng')
        )
        db.add(cliente)
        db.commit()
        db.refresh(cliente)
    else:
        cliente.nome_razao = nome_cliente
        if cnpj and not cliente.cnpj:
            cliente.cnpj = cnpj
        if whatsapp_phone:
            cliente.telefone = whatsapp_phone
        elif cliente.telefone and not whatsapp_phone:
            whatsapp_phone = ''.join(filter(str.isdigit, str(cliente.telefone)))
        if not cliente.lat and payload.get('lat'):
            cliente.lat = str(payload.get('lat'))
            cliente.lng = str(payload.get('lng'))
        db.commit()

    try:
        data_entrega_parsed = datetime.fromisoformat(data_entrega_str.replace('Z', '+00:00')) if data_entrega_str else datetime.utcnow()
    except:
        data_entrega_parsed = datetime.utcnow()

    # Gerenciamento de múltiplos endereços por raio de 1 km
    deliv_lat = payload.get('lat')
    deliv_lng = payload.get('lng')
    if deliv_lat and deliv_lng and cliente and cliente.cnpj:
        try:
            lat_f = float(str(deliv_lat).strip())
            lng_f = float(str(deliv_lng).strip())
            existentes = db.query(ClienteEndereco).filter(ClienteEndereco.fk_cliente == cliente.cnpj).all()
            matched_end = None
            for end in existentes:
                dist = haversine_km(lat_f, lng_f, end.lat, end.lng)
                if dist <= (end.raio_km or 1.0):
                    matched_end = end
                    break
            
            if matched_end:
                matched_end.total_entregas = (matched_end.total_entregas or 1) + 1
                matched_end.ultima_entrega = data_entrega_parsed
            else:
                obs_hint = " ".join([c.get("observacao", "") for c in cilindros_data if c.get("observacao")])
                regiao = get_region_name(lat_f, lng_f, obs_hint)
                is_primeiro = 1 if (not cliente.lat or len(existentes) == 0) else 0
                novo_end = ClienteEndereco(
                    fk_cliente=cliente.cnpj,
                    nome=f"Endereço {regiao}",
                    regiao=regiao,
                    lat=lat_f,
                    lng=lng_f,
                    raio_km=1.0,
                    is_principal=is_primeiro,
                    total_entregas=1,
                    ultima_entrega=data_entrega_parsed
                )
                db.add(novo_end)
                if is_primeiro or not cliente.lat:
                    cliente.lat = str(lat_f)
                    cliente.lng = str(lng_f)
            db.commit()
        except Exception as geo_err:
            print(f"[ERRO AGROUPAMENTO NOVO ENDERECO] {geo_err}")

    entrega = Entrega(
        numero_documento=numero_documento,
        nome_cliente=nome_cliente,
        fk_cliente=cnpj if cnpj else None,
        fk_motorista=current_user['id'],
        data_aplicacao=datetime.utcnow(),
        data_entrega=data_entrega_parsed,
        tipo_entrega=tipo_entrega,
        lat=payload.get('lat'),
        lng=payload.get('lng')
    )
    db.add(entrega)
    db.commit()
    db.refresh(entrega)
    print(f"[RASTREIO] Entrega {entrega.id} | Cliente: {nome_cliente} | CNPJ: {cnpj}")

    if fotos_pre_carregadas:
        entrega.fotos_urls = ",".join(fotos_pre_carregadas)
        db.commit()

    for cil in cilindros_data:
        cilindro = CilindroAplicado(
            fk_entrega=entrega.id,
            tipo_gas=cil.get('tipo_gas'),
            tamanho_gas=cil.get('tamanho_gas'),
            quantidade=cil.get('qtd', 1),
            data_validade=cil.get('validade') or "-",
            observacao=cil.get('obs'),
            marca=cil.get('marca')
        )
        db.add(cilindro)

    db.commit()

    if whatsapp_phone:
        print(f"[WHATSAPP] Agendando tarefa de envio em segundo plano para {whatsapp_phone}...")
        background_tasks.add_task(
            send_whatsapp_receipt_background,
            whatsapp_phone,
            nome_cliente,
            numero_documento,
            cilindros_data,
            fotos_pre_carregadas,
            current_user.get('nome', 'Motorista')
        )

    return {"status": "success", "id": entrega.id, "photos": fotos_pre_carregadas}

def generate_search_variants(term: str) -> list:
    if not term or not term.strip():
        return []
    term = term.strip()
    
    import re
    # 1. Padrao MM/YY (ex: 06/25 ou 6/25 ou 06-25 ou 6-25)
    match_mmyy = re.match(r"^(\d{1,2})[/.-](\d{2})$", term)
    if match_mmyy:
        m = match_mmyy.group(1).zfill(2)
        m_int = str(int(m))
        yy = match_mmyy.group(2)
        yyyy = f"20{yy}"
        return [f"{yyyy}-{m}", f"{m}/{yyyy}", f"{m}/{yy}", f"{m_int}/{yyyy}", f"{m_int}/{yy}", f"{yyyy}-{m_int}"]
        
    # 2. Padrao MM/YYYY (ex: 06/2025 ou 6/2025 ou 06-2025)
    match_mmyyyy = re.match(r"^(\d{1,2})[/.-](\d{4})$", term)
    if match_mmyyyy:
        m = match_mmyyyy.group(1).zfill(2)
        m_int = str(int(m))
        yyyy = match_mmyyyy.group(2)
        yy = yyyy[2:]
        return [f"{yyyy}-{m}", f"{m}/{yyyy}", f"{m}/{yy}", f"{m_int}/{yyyy}", f"{m_int}/{yy}", f"{yyyy}-{m_int}"]

    # 3. Padrao YYYY-MM (ex: 2025-06 ou 2025/06)
    match_yyyymm = re.match(r"^(\d{4})[/.-](\d{1,2})$", term)
    if match_yyyymm:
        yyyy = match_yyyymm.group(1)
        m = match_yyyymm.group(2).zfill(2)
        m_int = str(int(m))
        yy = yyyy[2:]
        return [f"{yyyy}-{m}", f"{m}/{yyyy}", f"{m}/{yy}", f"{m_int}/{yyyy}", f"{m_int}/{yy}", f"{yyyy}-{m_int}"]
        
    variants = [term]
    res = []
    for v in variants:
        if v not in res:
            res.append(v)
    return res

@app.get("/api/entregas/filtro")
async def filtrar_entregas(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    search: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    query = db.query(Entrega).outerjoin(Cliente, Entrega.fk_cliente == Cliente.cnpj)

    if start_date:
        try:
            query = query.filter(Entrega.data_entrega >= datetime.strptime(start_date, "%Y-%m-%d"))
        except: pass
    if end_date:
        try:
            query = query.filter(Entrega.data_entrega <= datetime.strptime(end_date, "%Y-%m-%d").replace(hour=23, minute=59))
        except: pass
    if search and search.strip():
        term_clean = search.strip()
        search_terms = generate_search_variants(term_clean)
        
        import re
        is_exact_date_search = bool(
            re.match(r"^(\d{1,2})[/.-](\d{2,4})$", term_clean) or 
            re.match(r"^(\d{4})[/.-](\d{1,2})$", term_clean)
        )

        if is_exact_date_search:
            date_conditions = [CilindroAplicado.data_validade.ilike(f"%{t}%") for t in search_terms]
            query = query.filter(Entrega.cilindros.any(or_(*date_conditions)))
        else:
            conditions = []
            for t in search_terms:
                conditions.extend([
                    Cliente.nome_razao.ilike(f"%{t}%"),
                    Cliente.cnpj.ilike(f"%{t}%"),
                    Entrega.nome_cliente.ilike(f"%{t}%"),
                    Entrega.numero_documento.ilike(f"%{t}%"),
                    Entrega.cilindros.any(CilindroAplicado.tipo_gas.ilike(f"%{t}%")),
                    Entrega.cilindros.any(CilindroAplicado.tamanho_gas.ilike(f"%{t}%")),
                    Entrega.cilindros.any(CilindroAplicado.marca.ilike(f"%{t}%")),
                    Entrega.cilindros.any(CilindroAplicado.data_validade.ilike(f"%{t}%")),
                    Entrega.cilindros.any(CilindroAplicado.observacao.ilike(f"%{t}%")),
                ])
            query = query.filter(or_(*conditions))

    entregas = query.order_by(Entrega.data_entrega.desc()).limit(50).all()

    result = []
    print(f"--- [DEBUG HISTÓRICO] Encontradas {len(entregas)} entregas ---")
    for e in entregas:
        nome = None
        if e.cliente:
            nome = e.cliente.nome_razao
        if not nome and e.fk_cliente:
            c = db.query(Cliente).filter(Cliente.cnpj == e.fk_cliente).first()
            if c:
                nome = c.nome_razao
        if not nome:
            nome = e.nome_cliente
        nome = (nome or "CLIENTE DESCONHECIDO").upper()

        print(f"ID: {e.id} | Cliente: {nome} | Data: {e.data_entrega} | NF: {e.numero_documento}")

        # Query operator name
        motorista_db = db.query(Usuario).filter(Usuario.id == e.fk_motorista).first()
        nome_operador = motorista_db.nome if motorista_db else "Operador Desconhecido"

        telefone = None
        if e.cliente and e.cliente.telefone:
            telefone = e.cliente.telefone
        elif e.fk_cliente:
            c = db.query(Cliente).filter(Cliente.cnpj == e.fk_cliente).first()
            if c and c.telefone:
                telefone = c.telefone

        result.append({
            "id": e.id,
            "data": e.data_entrega.strftime("%Y-%m-%dT%H:%M:%S") if e.data_entrega else None,
            "nf": e.numero_documento or "S/N",
            "cliente": nome.upper(),
            "telefone": telefone,
            "operador": nome_operador,
            "fotos": e.fotos_urls.split(",") if e.fotos_urls else [],
            "itens": [{"gas": i.tipo_gas, "tam": i.tamanho_gas, "qtd": i.quantidade, "validade": i.data_validade, "obs": i.observacao, "marca": i.marca} for i in e.cilindros]
        })
    return result

@app.get("/api/deletar_entrega/{id}")
async def deletar_entrega(id: int, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    if current_user.get("nivel_acesso") != "adm":
        raise HTTPException(status_code=403, detail="Acesso negado")
    entrega = db.query(Entrega).filter(Entrega.id == id).first()
    if not entrega:
        raise HTTPException(status_code=404, detail="Entrega não encontrada")
    db.delete(entrega)
    db.commit()
    return {"status": "deleted"}

@app.put("/api/entregas/{id}")
@app.post("/api/entregas/{id}/atualizar")
async def update_entrega(
    id: int,
    payload: dict,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    if current_user.get("nivel_acesso") != "adm":
        raise HTTPException(status_code=403, detail="Acesso negado. Apenas administradores podem editar registros do histórico.")
    
    entrega = db.query(Entrega).filter(Entrega.id == id).first()
    if not entrega:
        raise HTTPException(status_code=404, detail="Entrega não encontrada")

    raw_nome = payload.get('nome_cliente') or entrega.nome_cliente or 'CLIENTE DESCONHECIDO'
    nome_cliente = raw_nome.strip().upper()
    numero_documento = payload.get('numero_documento', entrega.numero_documento)
    data_entrega_str = payload.get('data_entrega')
    cilindros_data = payload.get('cilindros', [])
    fotos = payload.get('fotos', [])

    entrega.nome_cliente = nome_cliente
    entrega.numero_documento = numero_documento

    if data_entrega_str:
        try:
            entrega.data_entrega = datetime.fromisoformat(data_entrega_str.replace('Z', '+00:00'))
        except:
            pass

    if isinstance(fotos, list):
        entrega.fotos_urls = ",".join([f for f in fotos if f])
    elif isinstance(fotos, str):
        entrega.fotos_urls = fotos

    # Atualiza cliente se existir
    if entrega.fk_cliente:
        cliente = db.query(Cliente).filter(Cliente.cnpj == entrega.fk_cliente).first()
        if cliente:
            cliente.nome_razao = nome_cliente

    # Remove cilindros antigos e adiciona novos
    db.query(CilindroAplicado).filter(CilindroAplicado.fk_entrega == id).delete()
    
    for cil in cilindros_data:
        cilindro = CilindroAplicado(
            fk_entrega=entrega.id,
            tipo_gas=cil.get('tipo_gas') or cil.get('gas') or 'GÁS',
            tamanho_gas=cil.get('tamanho_gas') or cil.get('tam') or 'Padrão',
            quantidade=int(cil.get('quantidade') or cil.get('qtd') or 1),
            data_validade=cil.get('data_validade') or cil.get('validade') or "-",
            observacao=cil.get('observacao') or cil.get('obs'),
            marca=cil.get('marca')
        )
        db.add(cilindro)

    db.commit()
    db.refresh(entrega)
    return {"status": "success", "id": entrega.id}


@app.post("/api/entregas/{id}/reenviar-whatsapp")
async def reenviar_whatsapp(
    id: int, 
    payload: dict,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    entrega = db.query(Entrega).filter(Entrega.id == id).first()
    if not entrega:
        raise HTTPException(status_code=404, detail="Entrega não encontrada")

    whatsapp_phone = payload.get("whatsapp_phone")
    if not whatsapp_phone:
        if entrega.cliente and entrega.cliente.telefone:
            whatsapp_phone = entrega.cliente.telefone
        elif entrega.fk_cliente:
            c = db.query(Cliente).filter(Cliente.cnpj == entrega.fk_cliente).first()
            if c and c.telefone:
                whatsapp_phone = c.telefone

    if not whatsapp_phone:
        raise HTTPException(status_code=400, detail="Número de WhatsApp não fornecido e não cadastrado para este cliente")

    # Salva o telefone no cliente se ele não tinha
    clean_digits = ''.join(filter(str.isdigit, str(whatsapp_phone)))
    if clean_digits and entrega.cliente and not entrega.cliente.telefone:
        entrega.cliente.telefone = clean_digits
        db.commit()

    nome = "Cliente Desconhecido"
    if entrega.cliente:
        nome = entrega.cliente.nome_razao
    elif entrega.nome_cliente:
        nome = entrega.nome_cliente

    cilindros_data = [
        {
            "tipo_gas": cil.tipo_gas,
            "tamanho_gas": cil.tamanho_gas,
            "qtd": cil.quantidade,
            "obs": cil.observacao,
            "marca": cil.marca,
            "validade": cil.data_validade
        }
        for cil in entrega.cilindros
    ]

    fotos_pre_carregadas = entrega.fotos_urls.split(",") if entrega.fotos_urls else []

    # Query original operator name
    motorista_db = db.query(Usuario).filter(Usuario.id == entrega.fk_motorista).first()
    nome_operador = motorista_db.nome if motorista_db else "Motorista"

    background_tasks.add_task(
        send_whatsapp_receipt_background,
        whatsapp_phone,
        nome,
        entrega.numero_documento,
        cilindros_data,
        fotos_pre_carregadas,
        nome_operador
    )

    return {"status": "success", "message": "Reenvio agendado"}

@app.delete("/api/clientes/{cnpj}")
async def delete_cliente(cnpj: str, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    if current_user.get("nivel_acesso") != "adm":
        raise HTTPException(status_code=403, detail="Acesso negado")
    cliente = db.query(Cliente).filter(Cliente.cnpj == cnpj).first()
    if not cliente:
        raise HTTPException(status_code=404, detail="Cliente não encontrado")
    
    # Limpa referências de entrega para este cliente
    db.query(Entrega).filter(Entrega.fk_cliente == cnpj).update({Entrega.fk_cliente: None})
    
    db.delete(cliente)
    db.commit()
    return {"status": "deleted"}

@app.get("/api/admin/google-drive/auth-url")
async def get_google_drive_auth_url(request: Request, current_user: dict = Depends(get_current_user)):
    if current_user.get("nivel_acesso") != "adm":
        raise HTTPException(status_code=403, detail="Acesso negado")
    
    config = get_google_config()
    client_id = config.get("GOOGLE_CLIENT_ID")
    if not client_id:
        raise HTTPException(status_code=400, detail="Google Client ID não configurado nas configurações.")
        
    redirect_uri = config.get("GOOGLE_REDIRECT_URI")
    if redirect_uri:
        redirect_uri = redirect_uri.strip().rstrip('/')
    else:
        base_url = str(request.base_url).rstrip('/')
        if request.headers.get("x-forwarded-proto") == "https":
            base_url = base_url.replace("http://", "https://")
        redirect_uri = base_url + '/api/admin/google-drive/callback'
    print(f"[GOOGLE DRIVE OAUTH] redirect_uri: {redirect_uri}")
    
    scopes = "https://www.googleapis.com/auth/drive.file https://www.googleapis.com/auth/drive"
    
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": scopes,
        "access_type": "offline",
        "prompt": "select_account consent"
    }
    
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params)
    return {"url": url}

@app.get("/api/admin/google-drive/callback")
async def google_drive_callback(request: Request, code: str, state: Optional[str] = None):
    config = get_google_config()
    client_id = config.get("GOOGLE_CLIENT_ID")
    client_secret = config.get("GOOGLE_CLIENT_SECRET")
    print(f"[GOOGLE CALLBACK] client_id: {client_id}, client_secret (masked): {client_secret[:10]}...{client_secret[-5:] if client_secret else ''}")
    
    if not client_id or not client_secret:
        raise HTTPException(status_code=400, detail="Configurações do Google (Client ID ou Secret) incompletas no servidor.")
        
    redirect_uri = config.get("GOOGLE_REDIRECT_URI")
    if redirect_uri:
        redirect_uri = redirect_uri.strip().rstrip('/')
    else:
        base_url = str(request.base_url).rstrip('/')
        if request.headers.get("x-forwarded-proto") == "https":
            base_url = base_url.replace("http://", "https://")
        redirect_uri = base_url + '/api/admin/google-drive/callback'
    
    # Exchange code for token
    token_url = "https://oauth2.googleapis.com/token"
    payload = {
        "code": code,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code"
    }
    
    async with httpx.AsyncClient() as client:
        res = await client.post(token_url, data=payload)
        if res.status_code != 200:
            return RedirectResponse(url="/#admin-view?gdrive_oauth=error&detail=" + urllib.parse.quote(res.text))
            
        data = res.json()
        refresh_token = data.get("refresh_token")
        
        if not refresh_token:
            return RedirectResponse(url="/#admin-view?gdrive_oauth=warning_no_refresh")
            
        # Update config with the new refresh token
        config["GOOGLE_REFRESH_TOKEN"] = refresh_token
        
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(config, f, indent=4)
        except Exception as e:
            return RedirectResponse(url="/#admin-view?gdrive_oauth=error&detail=" + urllib.parse.quote(f"Erro ao salvar arquivo: {str(e)}"))
            
    return RedirectResponse(url="/#admin-view?gdrive_oauth=success")

@app.get("/api/admin/google-drive-config")
async def get_google_drive_config(current_user: dict = Depends(get_current_user)):
    if current_user.get("nivel_acesso") != "adm":
        raise HTTPException(status_code=403, detail="Acesso negado")
    
    config = get_google_config()
    
    # Read service account email if the file exists
    service_account_email = None
    service_account_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'service-account.json')
    if os.path.exists(service_account_path):
        try:
            with open(service_account_path, 'r', encoding='utf-8') as f:
                sa_data = json.load(f)
                service_account_email = sa_data.get("client_email")
        except Exception as e:
            print(f"Erro ao ler service-account.json: {e}")
            
    return {
        "GOOGLE_CLIENT_ID": config.get("GOOGLE_CLIENT_ID", ""),
        "GOOGLE_CLIENT_SECRET": config.get("GOOGLE_CLIENT_SECRET", ""),
        "GOOGLE_REFRESH_TOKEN": config.get("GOOGLE_REFRESH_TOKEN", ""),
        "DRIVE_ROOT_FOLDER_ID": config.get("DRIVE_ROOT_FOLDER_ID", ""),
        "USE_SERVICE_ACCOUNT": config.get("USE_SERVICE_ACCOUNT", False),
        "GOOGLE_REDIRECT_URI": config.get("GOOGLE_REDIRECT_URI", ""),
        "SERVICE_ACCOUNT_EMAIL": service_account_email
    }

@app.post("/api/admin/google-drive-config")
async def save_google_drive_config(payload: dict, current_user: dict = Depends(get_current_user)):
    if current_user.get("nivel_acesso") != "adm":
        raise HTTPException(status_code=403, detail="Acesso negado")
    
    config_data = {
        "GOOGLE_CLIENT_ID": payload.get("GOOGLE_CLIENT_ID", "").strip(),
        "GOOGLE_CLIENT_SECRET": payload.get("GOOGLE_CLIENT_SECRET", "").strip(),
        "GOOGLE_REFRESH_TOKEN": payload.get("GOOGLE_REFRESH_TOKEN", "").strip(),
        "DRIVE_ROOT_FOLDER_ID": payload.get("DRIVE_ROOT_FOLDER_ID", "").strip(),
        "USE_SERVICE_ACCOUNT": bool(payload.get("USE_SERVICE_ACCOUNT", False)),
        "GOOGLE_REDIRECT_URI": payload.get("GOOGLE_REDIRECT_URI", "").strip()
    }
    
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(config_data, f, indent=4)
        return {"status": "success", "message": "Configurações salvas com sucesso!"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erro ao salvar configurações: {str(e)}")

@app.post("/api/admin/google-drive-config/test")
async def test_google_drive_config(payload: dict, current_user: dict = Depends(get_current_user)):
    if current_user.get("nivel_acesso") != "adm":
        raise HTTPException(status_code=403, detail="Acesso negado")
    
    config_data = {
        "GOOGLE_CLIENT_ID": payload.get("GOOGLE_CLIENT_ID", "").strip(),
        "GOOGLE_CLIENT_SECRET": payload.get("GOOGLE_CLIENT_SECRET", "").strip(),
        "GOOGLE_REFRESH_TOKEN": payload.get("GOOGLE_REFRESH_TOKEN", "").strip(),
        "DRIVE_ROOT_FOLDER_ID": payload.get("DRIVE_ROOT_FOLDER_ID", "").strip(),
        "USE_SERVICE_ACCOUNT": bool(payload.get("USE_SERVICE_ACCOUNT", False)),
        "GOOGLE_REDIRECT_URI": payload.get("GOOGLE_REDIRECT_URI", "").strip()
    }
    
    try:
        service = get_drive_service(custom_config=config_data)
        root_id = config_data.get("DRIVE_ROOT_FOLDER_ID")
        if not root_id:
            return {"status": "error", "message": "ID da pasta raiz do Drive não foi fornecido"}
            
        results = service.files().list(q=f"'{root_id}' in parents and trashed = false", pageSize=1, fields="files(id, name)").execute()
        return {"status": "success", "message": "Conexão com Google Drive realizada com sucesso! Pasta raiz encontrada."}
    except Exception as e:
        err_msg = str(e)
        if "service-account.json" in err_msg or "FileNotFoundError" in err_msg:
            err_msg = "Arquivo service-account.json não encontrado no servidor."
        elif "invalid_grant" in err_msg or "expired or revoked" in err_msg:
            err_msg = "Token expirado ou revogado. Por favor, gere um novo refresh token."
        elif "client_id" in err_msg or "client_secret" in err_msg:
            err_msg = "Client ID ou Client Secret incorretos."
@app.get("/api/admin/google-drive-status")
async def get_google_drive_status(current_user: dict = Depends(get_current_user)):
    if current_user.get("nivel_acesso") != "adm":
        raise HTTPException(status_code=403, detail="Acesso negado")
    
    try:
        config = get_google_config()
        service = get_drive_service()
        root_id = config.get("DRIVE_ROOT_FOLDER_ID")
        if not root_id:
            return {"status": "error", "message": "ID da pasta raiz não configurado"}
        
        service.files().list(q=f"'{root_id}' in parents and trashed = false", pageSize=1, fields="files(id)").execute()
        return {"status": "success"}
    except Exception as e:
        err_msg = str(e)
        if "service-account.json" in err_msg or "FileNotFoundError" in err_msg:
            err_msg = "Arquivo service-account.json não encontrado."
        elif "invalid_grant" in err_msg or "expired or revoked" in err_msg:
            err_msg = "Token expirado ou revogado."
        elif "client_id" in err_msg or "client_secret" in err_msg:
            err_msg = "Client ID ou Client Secret incorretos."
        return {"status": "error", "message": err_msg}

@app.post("/api/upload-temp-photo")
async def upload_temp_photo(
    foto: UploadFile = File(...),
    client_name: Optional[str] = Form("Temp"),
    invoice_number: Optional[str] = Form("Temp"),
    current_user: dict = Depends(get_current_user)
):
    os.makedirs("temp", exist_ok=True)
    content = await foto.read()
    raw_file_path = os.path.join("temp", f"raw_{foto.filename}")
    with open(raw_file_path, "wb") as f:
        f.write(content)
        
    file_path = os.path.join("temp", f"temp_upload_{foto.filename}")
    success = compress_image_file(raw_file_path, file_path)
    
    if not success or not os.path.exists(file_path):
        if os.path.exists(file_path):
            os.remove(file_path)
        os.rename(raw_file_path, file_path)
    else:
        if os.path.exists(raw_file_path):
            os.remove(raw_file_path)
        
    try:
        res = upload_temp_file_to_drive(file_path, client_name, invoice_number)
        return {"drive_url": res["url"], "file_id": res["file_id"]}
    except Exception as e:
        err_msg = str(e)
        if "invalid_grant" in err_msg or "expired or revoked" in err_msg:
            err_msg = "Token expirado ou revogado no Google Drive. Verifique as configurações."
        raise HTTPException(status_code=500, detail=f"Erro ao enviar para o Drive: {err_msg}")
    finally:
        if os.path.exists(file_path):
            os.remove(file_path)

@app.delete("/api/delete-temp-photo/{file_id}")
async def delete_temp_photo(file_id: str, current_user: dict = Depends(get_current_user)):
    success = delete_file_from_drive(file_id)
    if success:
        return {"status": "success"}
    raise HTTPException(status_code=500, detail="Erro ao deletar do Google Drive")

@app.get("/api/whatsapp/status")
async def get_whatsapp_status(current_user: dict = Depends(get_current_user)):
    evo_url, evo_key, evo_instance = get_evolution_config()
    if not get_evolution_candidate_urls(evo_url) or not evo_key:
        return {"status": "error", "message": "Evolution API não configurada no .env"}

    headers = {"apikey": evo_key}

    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            r = await evolution_request(client, "GET", f"/instance/connectionState/{evo_instance}", headers=headers)
            if r.status_code == 200:
                data = r.json()
                instance_data = data.get("instance", {})
                state = instance_data.get("state")
                return {"status": "success", "state": state, "data": data}
            elif r.status_code == 404:
                return {"status": "success", "state": "close", "detail": "Instância ainda não criada"}
            else:
                return {"status": "error", "message": f"Erro na API ({r.status_code}): {r.text}"}
        except Exception as e:
            return {"status": "error", "message": f"Falha de conexão: {str(e)}"}

@app.get("/api/whatsapp/qr")
async def get_whatsapp_qr(current_user: dict = Depends(get_current_user)):
    evo_url, evo_key, evo_instance = get_evolution_config()
    if not get_evolution_candidate_urls(evo_url) or not evo_key:
        return {"status": "error", "message": "Evolution API não configurada no .env"}

    headers = {"apikey": evo_key}

    async with httpx.AsyncClient(timeout=20.0) as client:
        try:
            # 1. Verifica se a instância existe e se já está conectada
            state_res = await evolution_request(
                client, "GET", f"/instance/connectionState/{evo_instance}", headers=headers
            )
            instance_exists = state_res.status_code == 200
            if instance_exists:
                state_data = state_res.json()
                if state_data.get("instance", {}).get("state") == "open":
                    return {"status": "success", "already_connected": True, "message": "WhatsApp já está conectado!"}

            # 2. Cria a instância caso não exista (Evolution v1.8.7 pode retornar o QR direto na criação)
            if not instance_exists:
                payload_create = {
                    "instanceName": evo_instance,
                    "token": evo_key,
                    "qrcode": True,
                    "integration": "WHATSAPP-BAILEYS"
                }
                create_res = await evolution_request(
                    client, "POST", "/instance/create", headers=headers, json=payload_create
                )
                if create_res.status_code in (200, 201):
                    create_data = create_res.json()
                    qr_from_create = _extract_qr_base64(create_data)
                    if qr_from_create:
                        return {"status": "success", "base64": qr_from_create, "data": create_data}

            # 3. Busca o QR Code de conexão (com pequenas tentativas caso ainda esteja gerando)
            last_data = {}
            for attempt in range(3):
                r = await evolution_request(
                    client, "GET", f"/instance/connect/{evo_instance}", headers=headers
                )
                if r.status_code != 200:
                    return {"status": "error", "message": f"Erro ao conectar ({r.status_code}): {r.text}"}

                last_data = r.json()
                qr_base64 = _extract_qr_base64(last_data)
                if qr_base64:
                    return {"status": "success", "base64": qr_base64, "data": last_data}

                if attempt < 2:
                    await asyncio.sleep(1.0)

            return {
                "status": "error",
                "message": "QR Code não retornado pela Evolution API. Tente novamente em alguns segundos.",
                "detail": last_data
            }
        except Exception as e:
            return {"status": "error", "message": f"Falha de conexão: {str(e)}"}

@app.post("/api/whatsapp/disconnect")
async def disconnect_whatsapp(current_user: dict = Depends(get_current_user)):
    evo_url, evo_key, evo_instance = get_evolution_config()
    if not get_evolution_candidate_urls(evo_url) or not evo_key:
        return {"status": "error", "message": "Evolution API não configurada no .env"}

    headers = {"apikey": evo_key}

    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            r = await evolution_request(client, "DELETE", f"/instance/logout/{evo_instance}", headers=headers)
            if r.status_code in (404, 405):
                r = await evolution_request(client, "POST", f"/instance/logout/{evo_instance}", headers=headers)
            if r.status_code in (200, 201, 404):
                return {"status": "success", "detail": r.text}
            return {"status": "error", "message": f"Erro ao desconectar ({r.status_code}): {r.text}"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

# --- STATIC FILES ---
class NoCacheStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response

app.mount("/assets", StaticFiles(directory="assets"), name="assets")
app.mount("/", NoCacheStaticFiles(directory="frontend", html=True), name="frontend")
