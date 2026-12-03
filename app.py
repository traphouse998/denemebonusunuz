import os
import re
import uuid
import json
import hashlib
import datetime
import threading
import urllib.request as _urllib_req
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify, send_from_directory
from flask_sqlalchemy import SQLAlchemy
from dotenv import load_dotenv
from werkzeug.utils import secure_filename
from urllib.parse import urlparse, urlencode, urlunparse, parse_qs

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "denemebonusunuz-secret-2026")

db_url = os.getenv("DATABASE_URL", "sqlite:///sites.db")
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql://", 1)
app.config["SQLALCHEMY_DATABASE_URI"] = db_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024  # 2MB limit
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 86400  # statik dosyalar 1 gün önbellek (Cloudflare HIT)

CANONICAL_HOST = os.getenv("CANONICAL_HOST", "denemebonusunuz.xyz")
APEX_HOST = CANONICAL_HOST[4:] if CANONICAL_HOST.startswith("www.") else ""


@app.before_request
def _force_canonical_host():
    """www'suz (apex) domain isteklerini tek seferde 301 ile www'ya yönlendir."""
    host = request.host.split(":")[0].lower()
    if APEX_HOST and host == APEX_HOST:
        return redirect(f"https://{CANONICAL_HOST}{request.full_path.rstrip('?')}", code=301)


@app.after_request
def _static_cache_headers(resp):
    if request.path.startswith("/static/"):
        if resp.status_code == 200:
            resp.headers["Cache-Control"] = "public, max-age=86400"
        else:
            resp.headers["Cache-Control"] = "no-store"  # 404 vb. CDN'de önbelleklenmesin
    return resp

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_UPLOADS = os.path.join(BASE_DIR, "static", "uploads")
# Kalıcı yükleme klasörü: Railway'de UPLOAD_FOLDER=/app/data/uploads (volume). Deploy'da silinmez.
UPLOAD_FOLDER = os.environ.get("UPLOAD_FOLDER", REPO_UPLOADS)


@app.route("/static/uploads/<path:filename>")
def _serve_upload(filename):
    """Önce volume'daki yüklemeler, yoksa repo içindeki static/uploads."""
    if os.path.isfile(os.path.join(UPLOAD_FOLDER, filename)):
        return send_from_directory(UPLOAD_FOLDER, filename, max_age=86400)
    return send_from_directory(REPO_UPLOADS, filename, max_age=86400)
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp", "svg"}

db = SQLAlchemy(app)

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin123")


class Site(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    logo_url = db.Column(db.String(300), default="")
    bonus_text = db.Column(db.String(200), nullable=False)
    affiliate_link = db.Column(db.String(300), nullable=False)
    kategori = db.Column(db.String(50), default="guvenilir")  # vip / guvenilir / sevilen
    aktif = db.Column(db.Boolean, default=True)
    sira = db.Column(db.Integer, default=0)
    popup_gorsel = db.Column(db.String(300), default="")
    slug = db.Column(db.String(100), unique=True, nullable=True)  # kısa link: /git/betbom

    def badge_label(self):
        return {"vip": "VIP SPONSOR", "guvenilir": "GÜVENİLİR SİTE", "sevilen": "SEVİLEN SİTE"}.get(self.kategori, "")

    def toplam_tiklanma(self):
        return Click.query.filter_by(site_id=self.id).count()


class Click(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    site_id = db.Column(db.Integer, db.ForeignKey("site.id"), nullable=False)
    tarih = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    kaynak = db.Column(db.String(100), default="site")  # site / popup / telegram / google / influencer adı
    user_agent = db.Column(db.String(300), default="")
    ip_hash = db.Column(db.String(64), default="")      # SHA256(IP) — privacy-safe
    ip_kismi = db.Column(db.String(20), default="")     # örn: 85.123.45.xxx
    referer = db.Column(db.String(500), default="")     # hangi sayfadan geldi
    cihaz = db.Column(db.String(20), default="")        # masaustu / mobil / tablet
    sehir = db.Column(db.String(100), default="")       # İstanbul, Ankara...
    ulke = db.Column(db.String(100), default="")        # Turkey, Germany...


class ImportQueue(db.Model):
    """Telegram scraper'dan gelen, onay bekleyen site kayıtları."""
    __tablename__ = "import_queue"
    id              = db.Column(db.Integer, primary_key=True)
    grup_id         = db.Column(db.BigInteger, default=0)
    grup_adi        = db.Column(db.String(200), default="")
    mesaj_id        = db.Column(db.BigInteger, default=0)
    tarih           = db.Column(db.String(50), default="")
    metin           = db.Column(db.Text, default="")
    affiliate_link  = db.Column(db.String(500), default="")
    tum_linkler     = db.Column(db.Text, default="[]")   # JSON string
    gorsel_url      = db.Column(db.String(500), default="")
    site_adi_tahmini = db.Column(db.String(200), default="")
    durum           = db.Column(db.String(20), default="bekliyor")  # bekliyor/onaylandi/reddedildi
    eklendi         = db.Column(db.DateTime, default=datetime.datetime.utcnow)

    def linkler(self):
        try:
            return json.loads(self.tum_linkler)
        except Exception:
            return [self.affiliate_link] if self.affiliate_link else []


class LinkKural(db.Model):
    """Global veya per-site link yöneticisi."""
    id = db.Column(db.Integer, primary_key=True)
    ad = db.Column(db.String(100), nullable=False)           # "Global Link", "Telegram"
    hedef_url = db.Column(db.String(500), nullable=False)    # gerçek affiliate URL
    aktif = db.Column(db.Boolean, default=True)
    global_override = db.Column(db.Boolean, default=False)  # True → tüm sitelerin linki bu olur
    utm_source = db.Column(db.String(100), default="")
    utm_medium = db.Column(db.String(100), default="")
    utm_campaign = db.Column(db.String(100), default="")
    aciklama = db.Column(db.String(300), default="")
    olusturuldu = db.Column(db.DateTime, default=datetime.datetime.utcnow)


class Setting(db.Model):
    key = db.Column(db.String(100), primary_key=True)
    value = db.Column(db.Text, default="")


class Page(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(100), unique=True, nullable=False)
    baslik = db.Column(db.String(200), nullable=False)
    icerik = db.Column(db.Text, default="")
    meta_aciklama = db.Column(db.String(300), default="")
    aktif = db.Column(db.Boolean, default=True)
    guncellendi = db.Column(db.DateTime, default=__import__("datetime").datetime.utcnow)


SETTING_DEFAULTS = {
    "site_adi": "🎰 denemebonusunuz",
    "meta_baslik": "Deneme Bonusu Veren Siteler 2026 — Çevrimsiz & Yatırımsız Güncel Liste",
    "renk_birincil": "#00c9a7",
    "renk_arka": "#0a0f1e",
    "renk_kart": "#0d1320",
    "renk_sinir": "#1a2340",
    "renk_yazi": "#e0e0e0",
    "banner_etiket": "DUYURULAR · FREESPIN KODLARI · NAKİT ÇEKİLİŞLER",
    "banner_alt": "Çevrimsiz bonuslar ve büyük çekilişler seni bekliyor!",
    "telegram_link": "https://t.me/ozeloranb",
    "telegram_metin": "📲 Hemen Telegram'a Katıl!",
    "footer_metin": "© 2026 denemebonusunuz.xyz · Tüm hakları saklıdır.",
    "footer_alt": "18+ · Sorumlu Oyun · Kumar bağımlılığı konusunda yardım için ilgili kuruluşlara başvurun.",
    "liste_basligi": "🏆 En Popüler Bonus Listesi",
    "popup_aktif": "1",
    "ozel_css": "",
}


def get_settings():
    rows = {s.key: s.value for s in Setting.query.all()}
    merged = dict(SETTING_DEFAULTS)
    merged.update(rows)
    return merged


# Gunicorn ile de çalışsın diye uygulama başlarken DB'yi kur
EK_SITELER_DOSYASI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "ek_siteler.json")


def _slug_uret(ad):
    tr = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")
    return re.sub(r"[^a-z0-9]+", "-", (ad or "").translate(tr).lower()).strip("-")


def _ek_siteleri_ekle():
    """data/ek_siteler.json'daki siteleri bir kez ekler: VIP'lerin altında, 'liste' kategorisinde,
    her biri kendi /git/<slug> kısa linkiyle. Ayar kaydı kilit görevi görür: iki gunicorn çalışanı
    aynı anda açılsa da yalnızca biri ekler, admin'den silinen site sonraki açılışta geri gelmez.
    Adresi bilinmeyen site pasif eklenir; admin'den link girilip aktif yapılır."""
    from sqlalchemy.exc import IntegrityError
    kilit = Setting(key="ek_siteler_2026_12", value="eklendi")
    try:
        db.session.add(kilit)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return
    try:
        with open(EK_SITELER_DOSYASI, encoding="utf-8") as f:
            siteler = json.load(f)
        eklenen = 0
        for s in siteler:
            if Site.query.filter((Site.slug == s["slug"]) | (Site.name == s["name"])).first():
                continue
            db.session.add(Site(
                name=s["name"], slug=s["slug"], bonus_text=s["bonus_text"], logo_url=s["logo_url"],
                affiliate_link=s["affiliate_link"], kategori="liste", sira=s["sira"],
                aktif=bool(s["affiliate_link"]),
            ))
            eklenen += 1
        db.session.commit()
        # Kısa linki olmayan mevcut sitelere de addan bir tane ver (/git/betcio); /r/<id> çalışmaya devam eder
        alinan = {s.slug for s in Site.query.filter(Site.slug.isnot(None)).all()}
        for site in Site.query.filter((Site.slug.is_(None)) | (Site.slug == "")).all():
            temel = _slug_uret(site.name) or f"site-{site.id}"
            aday, n = temel, 2
            while aday in alinan:
                aday, n = f"{temel}-{n}", n + 1
            site.slug = aday
            alinan.add(aday)
        db.session.commit()
        print(f"Ek siteler: {eklenen} site eklendi")
    except Exception as e:
        db.session.rollback()
        db.session.delete(db.session.merge(kilit))  # sonraki açılışta tekrar denensin
        db.session.commit()
        print(f"Ek siteler eklenemedi: {e}")


def _dolgu_aktif_et():
    """Linki olmayan (pasif) dolgu sitelerini Betbom linkiyle aktif eder — liste kalabalık görünsün.
    Bir kez çalışır (kilit). Betbom'un kendi linki dinamik alınır."""
    from sqlalchemy.exc import IntegrityError
    kilit = Setting(key="dolgu_aktif_2026_12", value="")
    try:
        db.session.add(kilit)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return
    try:
        bb = Site.query.filter_by(name="Betbom").first()
        link = (bb.affiliate_link if bb and bb.affiliate_link else "https://cutt.rest/btb-00036-denemebonus")
        n = 0
        for s in Site.query.filter((Site.affiliate_link.is_(None)) | (Site.affiliate_link == "")).all():
            if s.name == "Betbom":
                continue
            s.affiliate_link = link
            s.aktif = True
            n += 1
        db.session.commit()
        print(f"Dolgu aktif: {n} site aktifleştirildi")
    except Exception as e:
        db.session.rollback()
        db.session.delete(db.session.merge(kilit))
        db.session.commit()
        print(f"Dolgu aktifleştirilemedi: {e}")


def _betbom_link_fix():
    """denemebonusunuz'a özel: klon sırasında devralınan eski (denemebonuscuyuz) t2ly linkini
    bu sitenin kendi Betbom linkiyle değiştir. Bir kez çalışır (kilit)."""
    from sqlalchemy.exc import IntegrityError
    kilit = Setting(key="betbom_link_fix_cutt_2026", value="")
    try:
        db.session.add(kilit)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return
    try:
        eski = "https://t2ly.io/00dll"
        yeni = "https://cutt.rest/btb-00036-denemebonus"
        n = 0
        for s in Site.query.filter(Site.affiliate_link == eski).all():
            s.affiliate_link = yeni
            n += 1
        db.session.commit()
        print(f"Betbom link fix: {n} site güncellendi -> {yeni}")
    except Exception as e:
        db.session.rollback()
        db.session.delete(db.session.merge(kilit))
        db.session.commit()
        print(f"Betbom link fix hatası: {e}")


with app.app_context():
    db.create_all()

    # Eksik kolonları ekle (SQLite migration)
    try:
        import sqlalchemy as _sa
        with db.engine.connect() as _conn:
            _inspector = _sa.inspect(db.engine)
            _tables = _inspector.get_table_names()
            if "site" in _tables:
                _cols = [c["name"] for c in _inspector.get_columns("site")]
                if "popup_gorsel" not in _cols:
                    _conn.execute(_sa.text("ALTER TABLE site ADD COLUMN popup_gorsel VARCHAR(300) DEFAULT ''"))
                    _conn.commit()
                if "slug" not in _cols:
                    _conn.execute(_sa.text("ALTER TABLE site ADD COLUMN slug VARCHAR(100)"))
                    _conn.commit()
            if "click" in _tables:
                _click_cols = [c["name"] for c in _inspector.get_columns("click")]
                for _col, _typ in [
                    ("ip_hash","VARCHAR(64)"),("referer","VARCHAR(500)"),("cihaz","VARCHAR(20)"),
                    ("ip_kismi","VARCHAR(20)"),("sehir","VARCHAR(100)"),("ulke","VARCHAR(100)"),
                ]:
                    if _col not in _click_cols:
                        _conn.execute(_sa.text(f"ALTER TABLE click ADD COLUMN {_col} {_typ} DEFAULT ''"))
                        _conn.commit()
    except Exception as _e:
        print(f"Migration uyarısı: {_e}")
    try:
        from sqlalchemy import text as _ix_text
        with db.engine.connect() as _ix_conn:
            _ix_conn.execute(_ix_text("CREATE INDEX IF NOT EXISTS ix_click_tarih ON click (tarih)"))
            _ix_conn.execute(_ix_text("CREATE INDEX IF NOT EXISTS ix_click_site_tarih ON click (site_id, tarih)"))
            _ix_conn.commit()
    except Exception as _e:
        print(f"Index uyarısı: {_e}")
    # ── Tek seferlik dönüşüm: eski slot sitesi içeriğini temizle, temiz aggregator seed'i çalışsın ──
    try:
        if not Setting.query.get("reset_aggregator_2026"):
            Click.query.delete()
            ImportQueue.query.delete()
            LinkKural.query.delete()
            Site.query.delete()
            Page.query.delete()
            Setting.query.delete()
            db.session.commit()
            db.session.add(Setting(key="reset_aggregator_2026", value="done"))
            db.session.commit()
            print("Aggregator reset: eski içerik temizlendi")
    except Exception as _e:
        db.session.rollback()
        print(f"Reset uyarısı: {_e}")
    if Site.query.count() == 0:
        betbom = Site(
            name="Betbom",
            logo_url="/static/images/betbom.png",
            bonus_text="2.000 TL DENEME BONUSU | %250 İLK KAYIP",
            affiliate_link="https://cutt.rest/btb-00036-denemebonus",
            kategori="vip",
            sira=1,
        )
        db.session.add(betbom)
        db.session.commit()

    # Varsayılan sayfaları içerikleriyle oluştur
    _PAGES = [
        ("bonus-rehberi", "Deneme Bonusu Rehberi 2025 — Tam Kılavuz",
         "Deneme bonusu rehberi: türleri, çevrim şartları, çevrimsiz bonus farkı ve en iyi bonus nasıl seçilir.",
         """<h2>Deneme Bonusu Rehberi 2025 — Tam Kılavuz</h2>
<p>Deneme bonusu, bahis ve casino sitelerinin yeni üye olan kullanıcılara yatırım şartı aramadan verdiği ücretsiz oyun kredisidir. Kendi paranı riske atmadan siteyi tanıman ve gerçek para kazanman için sunulan bu fırsatlar doğru kullanıldığında ciddi kazançlar sağlayabilir.</p>
<h2>Bonus Çeşitleri</h2>
<h3>💰 Nakit Deneme Bonusu</h3><p>Doğrudan hesabına tanımlanan, belirli çevrim şartlarını tamamladıktan sonra çekebileceğin bonus türüdür.</p>
<h3>🎰 Freespin</h3><p>Slot oyunlarında kullanmak üzere verilen ücretsiz çevirme hakkıdır. Kazanımlar düşük çevrimle gerçek paraya dönüşür.</p>
<h3>🏆 Kayıp Bonusu (Cashback)</h3><p>Belirli dönemde yaptığın kayıpların yüzdesinin iade edildiği bonus. Örnek: %20 haftalık kayıp iadesi.</p>
<h3>📈 Yatırım Bonusu</h3><p>İlk yatırımına özel verilen bonus. Genellikle yatırdığın miktarın %50–%300'ü kadar ek bakiye tanımlanır.</p>
<hr>
<h2>Çevrim Şartı Nedir?</h2>
<p>Bonusu çekebilmek için bahse girmen gereken toplam miktarı belirler. 100₺ bonus ve 5x çevrim varsa 500₺ bahis yapman gerekir.</p>
<blockquote>⚠️ <strong>Dikkat:</strong> Çevrimsiz bonuslar çekim kısıtı olmadan doğrudan kullanılabilir.</blockquote>
<table><thead><tr><th>Bonus</th><th>Çevrim</th><th>Gereken Bahis</th><th>Zorluk</th></tr></thead>
<tbody><tr><td>500₺</td><td>1x</td><td>500₺</td><td>✅ Kolay</td></tr>
<tr><td>500₺</td><td>5x</td><td>2.500₺</td><td>⚠️ Orta</td></tr>
<tr><td>500₺</td><td>30x</td><td>15.000₺</td><td>❌ Zor</td></tr></tbody></table>
<hr>
<h2>Dikkat Edilmesi Gerekenler</h2>
<ul><li><strong>Şart ve Koşulları Oku:</strong> Her bonusun farklı çevrim, süre ve kısıtlamaları vardır.</li>
<li><strong>Geçerlilik Süresini Kontrol Et:</strong> Çoğu bonus 7–30 gün içinde kullanılmazsa iptal olur.</li>
<li><strong>VPN Kullanma:</strong> VPN ile üye olunması çoğu sitede bonus iptaline neden olur.</li></ul>
<blockquote>✅ Sitemizde listelenen tüm siteler güvenilirlik testinden geçirilmiştir.</blockquote>"""),

        ("blog", "Blog — Bonus Rehberleri ve Casino Haberleri 2025",
         "Deneme bonusu stratejileri, casino siteleri haberleri ve freespin rehberleri. 2025 güncel içerikler.",
         """<h2>Blog — Deneme Bonusu Rehberleri 2025</h2>
<p>Bahis ve casino dünyasının en güncel bonus haberlerini, stratejilerini ve kullanıcı rehberlerini burada bulabilirsin.</p>
<hr>

<article>
<h2>🏆 2025'te Deneme Bonusu Nasıl Maksimize Edilir?</h2>
<p><em>Yayın tarihi: Mayıs 2025</em></p>
<p>Deneme bonuslarından en yüksek verimi almak için birkaç temel strateji bilmek yeterlidir. Yanlış adımlar bonusunun iptal olmasına ya da çekim yapamamana yol açabilir.</p>
<h3>1. Çevrim Şartını Önceden Hesapla</h3>
<p>Bir bonus almadan önce çevrim oranını kontrol et. 500₺ bonus ve 10x çevrim varsa 5.000₺ bahis yapman gerekir. Bu hesabı önceden yapmazsan bonus bakiyeni harcarsın ama çekemezsin.</p>
<h3>2. Düşük Çevrimli Oyunları Tercih Et</h3>
<p>Slot oyunlarının büyük çoğunluğu bonusa %100 katkı sağlar. Canlı casino oyunları ise genellikle %10–20 katkı sağlar, dolayısıyla çevrimi tamamlamak çok daha zor olur.</p>
<h3>3. Çevrimsiz Bonusları Öncelikle Değerlendir</h3>
<p>Çevrim şartı olan bonuslar yerine mümkün olduğunca çevrimsiz bonusları tercih et. Kazancını şartsız çekebilirsin.</p>
<blockquote>✅ Güncel çevrimsiz bonus listesi için <a href="/">ana sayfamızı</a> ziyaret et.</blockquote>
</article>
<hr>

<article>
<h2>🎰 Freespin ile Para Kazanmak Mümkün mü? Gerçekler</h2>
<p><em>Yayın tarihi: Mayıs 2025</em></p>
<p>Kısa cevap: Evet, mümkün. Fakat bazı önemli noktaları bilmeden freespin'e başlarsan hayal kırıklığı yaşayabilirsin.</p>
<h3>Freespin Kazancı Gerçek mi?</h3>
<p>Freespin kazancı gerçek paradır. Ancak çoğu sitede bu kazanç önce bonus bakiyesine eklenir. Bonus bakiyesini gerçek paraya çevirmek için belirli bir çevrim şartını tamamlaman gerekebilir.</p>
<h3>Çevrimsiz Freespin mi, Çevrimli mi?</h3>
<table><thead><tr><th>Özellik</th><th>Çevrimsiz Freespin</th><th>Çevrimli Freespin</th></tr></thead>
<tbody>
<tr><td>Kazanç</td><td>Direkt gerçek bakiye</td><td>Önce bonus bakiyesi</td></tr>
<tr><td>Çekim Kolaylığı</td><td>✅ Anında</td><td>⚠️ Şart tamamlanınca</td></tr>
<tr><td>Değer</td><td>⭐⭐⭐⭐⭐</td><td>⭐⭐⭐</td></tr>
</tbody></table>
<blockquote>📲 Anlık freespin kodları için <a href="https://t.me/ozeloranb" target="_blank">Telegram kanalımıza</a> katıl!</blockquote>
</article>
<hr>

<article>
<h2>📋 Casino Sitesi Seçerken Dikkat Edilmesi Gereken 5 Kriter</h2>
<p><em>Yayın tarihi: Nisan 2025</em></p>
<p>Piyasada yüzlerce bahis sitesi var. Doğru siteyi seçmek hem güvenliğin hem de kazancın açısından kritik.</p>
<h3>1. Lisans ve Yasal Durum</h3>
<p>Güvenilir siteler Malta, Curaçao veya İngiltere'den lisans almaktadır. Lisanssız sitelerde para çekmekte sorun yaşayabilirsin.</p>
<h3>2. Ödeme Hızı</h3>
<p>Kazancını hızlı çekebilmek önemlidir. Güvenilir siteler 24 saat içinde ödeme yapar.</p>
<h3>3. Bonus Şartları</h3>
<p>Düşük çevrim şartlı, yüksek bonus miktarlı siteleri tercih et. 5x çevrim, 30x çevrimden çok daha avantajlıdır.</p>
<h3>4. Müşteri Desteği</h3>
<p>7/24 canlı destek sunan siteler sorunlarını hızlı çözer. Destek kalitesi sitenin güvenilirliğinin göstergesidir.</p>
<h3>5. Kullanıcı Yorumları</h3>
<p>Forumlarda ve sosyal medyada sitenin ödeme geçmişini araştır. Sitemizde yalnızca pozitif geçmişe sahip siteler listelenir.</p>
<blockquote>✅ Güvenilir site listesi için <a href="/">tıkla</a>.</blockquote>
</article>"""),

        ("hakkimizda", "Hakkımızda",
         "denemebonusunuz.xyz hakkında bilgi.",
         """<h2>Hakkımızda</h2>
<p>denemebonusunuz.xyz, Türkiye'nin en güncel ve güvenilir casino &amp; bahis bonus rehberidir. Amacımız; kullanıcıların en avantajlı deneme bonuslarına, freespin fırsatlarına ve kayıp iadelerine kolayca ulaşmasını sağlamaktır.</p>
<h2>Neden denemebonusunuz.xyz?</h2>
<ul><li>✅ <strong>Güncel Bilgi:</strong> Bonus listelerimiz düzenli olarak güncellenir.</li>
<li>✅ <strong>Bağımsız İnceleme:</strong> Siteleri tarafsız değerlendiriyor, ödeme güvenilirliğini test ediyoruz.</li>
<li>✅ <strong>Şeffaf İçerik:</strong> Çevrim şartları ve bonus süreleri açıkça belirtilir.</li>
<li>✅ <strong>Telegram Topluluğu:</strong> Anlık freespin kodları ve nakit çekilişler paylaşıyoruz.</li></ul>
<blockquote>⚠️ Bu site yalnızca bilgilendirme amaçlıdır. 18 yaşından küçüklerin erişimi yasaktır.</blockquote>"""),

        ("sss", "Sık Sorulan Sorular",
         "Deneme bonusu hakkında sık sorulan sorular ve cevapları.",
         """<h2>Sık Sorulan Sorular</h2>
<h3>❓ Deneme bonusu gerçekten çekilebilir mi?</h3>
<p>Evet, çevrim şartını tamamladıktan sonra çekilebilir. Çevrimsiz bonuslar ise direkt çekilebilir.</p>
<h3>❓ Birden fazla sitede deneme bonusu alabilir miyim?</h3>
<p>Evet, farklı sitelerden alabilirsiniz. Ancak aynı sitede birden fazla hesap açmak bonus iptaline neden olur.</p>
<h3>❓ Yatırım yapmak zorunda mıyım?</h3>
<p>Hayır. Deneme bonusu tanımı gereği yatırım şartı olmaksızın verilir.</p>
<h3>❓ Freespin kazancını nasıl çekebilirim?</h3>
<p>Kazançlar bonus bakiyesi olarak eklenir. Çevrim şartını tamamladıktan sonra gerçek para olarak çekebilirsin.</p>
<h3>❓ Bonus kullanırken hesabım bloke olabilir mi?</h3>
<p>Kurallara uygun oynandığında hayır. VPN kullanımı veya birden fazla hesap bloke sebebi olabilir.</p>
<h3>❓ Sitemizde listelenen siteler güvenilir mi?</h3>
<p>Evet. Tüm siteler ödeme güvenilirliği ve müşteri desteği açısından incelenmiştir.</p>
<hr>
<blockquote>📩 <strong>Sorunuz mu var?</strong> Telegram kanalımızdan bize ulaşabilirsiniz.</blockquote>"""),

        ("gizlilik", "Gizlilik Politikası",
         "Gizlilik politikası ve kullanım koşulları.",
         """<h2>Gizlilik Politikası</h2>
<p>Son güncelleme: Mayıs 2025</p>
<h3>Toplanan Bilgiler</h3>
<p>denemebonusunuz.xyz hiçbir kişisel veri toplamamaktadır. Üyelik veya ödeme gerektirmez.</p>
<h3>Çerezler</h3>
<p>Kullanıcı deneyimini iyileştirmek amacıyla temel analitik çerezler kullanılabilir. Kişisel bilgi içermez.</p>
<h3>Affiliate Bildirimi</h3>
<p>Sitemizde yer alan bazı linkler affiliate linkleridir. Bu durum inceleme sonuçlarımızı etkilemez.</p>
<h3>İletişim</h3>
<p>Sorularınız için Telegram kanalımız üzerinden iletişime geçebilirsiniz.</p>"""),

        ("cevrimsiz-deneme-bonusu", "Çevrimsiz Deneme Bonusu Veren Siteler 2025",
         "2025'in en iyi çevrimsiz deneme bonusu veren bahis ve casino siteleri. Yatırımsız, çevrimsiz bonus listesi.",
         """<h2>Çevrimsiz Deneme Bonusu Nedir?</h2>
<p><strong>Çevrimsiz deneme bonusu</strong>, aldığın bonus parayı herhangi bir bahis şartı olmadan direkt olarak çekebileceğin bonus türüdür. Normal bonuslarda 10x–30x çevrim şartı varken, çevrimsiz bonuslarda bu şart sıfırdır.</p>
<blockquote>✅ <strong>Örnek:</strong> 500₺ çevrimsiz deneme bonusu aldıysan, doğrudan 500₺ çekme talebinde bulunabilirsin.</blockquote>
<h2>Çevrimsiz Bonus ile Normal Bonus Farkı</h2>
<table><thead><tr><th>Özellik</th><th>Çevrimsiz Bonus</th><th>Normal Bonus</th></tr></thead>
<tbody>
<tr><td>Çekim Şartı</td><td>✅ Yok</td><td>❌ 5x–30x çevrim</td></tr>
<tr><td>Kullanım Kolaylığı</td><td>✅ Çok kolay</td><td>⚠️ Şartlı</td></tr>
<tr><td>Kazanç Riski</td><td>✅ Düşük</td><td>❌ Yüksek</td></tr>
<tr><td>Miktar</td><td>100₺–2000₺</td><td>500₺–5000₺</td></tr>
</tbody></table>
<h2>2025 En İyi Çevrimsiz Deneme Bonusu Veren Siteler</h2>
<p>Sitemizde listelenen siteler, 2025 yılı itibarıyla güncel çevrimsiz bonus kampanyaları sunan güvenilir platformlardır. Listeyi görmek için <a href="/">ana sayfamızı</a> ziyaret edin.</p>
<h2>Çevrimsiz Bonus Nasıl Alınır?</h2>
<ul>
<li>✅ Sitemizden bonus almak istediğin siteye tıkla</li>
<li>✅ Ücretsiz kayıt ol (yatırım gerekmez)</li>
<li>✅ Üyelik bonusunu talep et</li>
<li>✅ Bonusu kullan ve kazancını çek</li>
</ul>
<blockquote>⚠️ Çevrimsiz bonuslar sınırlı sürelidir. Kampanyaların anlık durumu için <a href="/">listeyi kontrol edin</a>.</blockquote>"""),

        ("freespin-veren-siteler", "Freespin Veren Siteler 2025 — Bedava Spin Bonusu",
         "2025'te bedava freespin veren güvenilir casino siteleri. Yatırımsız freespin, kayıt bonusu ve slot spinleri.",
         """<h2>Freespin Nedir?</h2>
<p><strong>Freespin</strong> (bedava spin), casino slot oyunlarında ücretsiz döndürme hakkı veren bonus türüdür. Kendi paranı harcamadan slot oynayabilir ve gerçek para kazanabilirsin.</p>
<h2>Freespin Türleri</h2>
<h3>🎰 Kayıt Freespin</h3>
<p>Siteye üye olunca yatırım yapmadan verilen spinlerdir. Genellikle 10–100 spin arasındadır.</p>
<h3>🎰 Yatırım Freespini</h3>
<p>İlk yatırımla birlikte verilen ek spin hakkıdır. Örneğin "100₺ yatır, 50 freespin kazan."</p>
<h3>🎰 Çevrimsiz Freespin</h3>
<p>Spin kazancını çevrim şartı olmadan çekebilirsin. En değerli freespin türüdür.</p>
<h2>Freespin Kazancı Nasıl Çekilir?</h2>
<ol>
<li>Spinleri oyna ve kazancını biriktir</li>
<li>Kazanç otomatik olarak bonus bakiyene eklenir</li>
<li>Çevrim şartı varsa belirtilen miktarda bahis yap</li>
<li>Şartı tamamlayınca çekim talebi oluştur</li>
</ol>
<h2>En İyi Freespin Bonusu Veren Siteler</h2>
<p>Güncel freespin bonusu veren sitelerin tam listesi için <a href="/">ana sayfamıza</a> bakın. Liste her gün güncellenmektedir.</p>
<blockquote>📲 Anlık freespin kodları için Telegram kanalımıza katılın!</blockquote>"""),

        ("kayip-bonusu", "Kayıp Bonusu (Cashback) Veren Siteler 2025",
         "Kayıp bonusu ve cashback veren bahis siteleri 2025. Haftalık ve günlük kayıp iadesi kampanyaları.",
         """<h2>Kayıp Bonusu (Cashback) Nedir?</h2>
<p><strong>Kayıp bonusu</strong> ya da <strong>cashback</strong>, belirli bir dönemde yaptığın net kayıpların belirli bir yüzdesinin sana iade edildiği bonus türüdür.</p>
<blockquote>✅ <strong>Örnek:</strong> %20 haftalık kayıp iadesi: Haftada 1.000₺ kaybettiysen 200₺ bonus iade edilir.</blockquote>
<h2>Kayıp Bonusu Hesaplama</h2>
<table><thead><tr><th>Kayıp Miktarı</th><th>İade Oranı</th><th>Geri Alınan</th></tr></thead>
<tbody>
<tr><td>500₺</td><td>%10</td><td>50₺</td></tr>
<tr><td>1.000₺</td><td>%20</td><td>200₺</td></tr>
<tr><td>5.000₺</td><td>%25</td><td>1.250₺</td></tr>
</tbody></table>
<h2>Haftalık vs Günlük Kayıp Bonusu</h2>
<ul>
<li><strong>Günlük:</strong> Her gün hesaplanır, riskini düşürür</li>
<li><strong>Haftalık:</strong> Daha yüksek iade miktarı sunar</li>
<li><strong>Aylık:</strong> En yüksek miktarlı iadeler bu kategoridedir</li>
</ul>
<h2>Kayıp Bonusu Veren Güvenilir Siteler</h2>
<p>Güncel kayıp bonusu ve cashback kampanyaları için <a href="/">ana sayfamızdaki</a> site listesini inceleyin.</p>"""),

        ("deneme-bonusu-nasil-alinir", "Deneme Bonusu Nasıl Alınır? — Adım Adım Rehber",
         "Deneme bonusu nasıl alınır? Yatırımsız bonus alma, çevrim şartı ve çekim süreci hakkında kapsamlı rehber.",
         """<h2>Deneme Bonusu Nasıl Alınır?</h2>
<p>Deneme bonusu almak oldukça basittir. Aşağıdaki adımları takip ederek dakikalar içinde bonusunu alabilirsin.</p>
<h3>Adım 1: Site Seç</h3>
<p><a href="/">Sitemizin ana sayfasında</a> listelenen sitelerden birine tıkla. Bonus miktarı ve çevrim şartını karşılaştır.</p>
<h3>Adım 2: Üye Ol</h3>
<p>Seçtiğin siteye git ve ücretsiz kayıt formunu doldur. Ad, soyad, telefon ve e-posta bilgilerin yeterlidir. <strong>Yatırım yapma gerekliliği yoktur.</strong></p>
<h3>Adım 3: Bonusu Talep Et</h3>
<p>Üyelik onaylandıktan sonra "Bonus Talep Et" veya "Promosyonlar" bölümüne git. Deneme bonusunu seç ve onayla.</p>
<h3>Adım 4: Bonus Kullan</h3>
<p>Bonus bakiyen hesabına tanımlandıktan sonra istediğin oyunda kullanabilirsin.</p>
<h3>Adım 5: Çekim Yap</h3>
<p>Çevrim şartını tamamladıktan sonra çekim talebi oluştur. Çevrimsiz bonuslarda bu adımı atlayabilirsin.</p>
<h2>Sık Yapılan Hatalar</h2>
<ul>
<li>❌ <strong>VPN kullanmak:</strong> Bonus iptaline yol açar</li>
<li>❌ <strong>Birden fazla hesap:</strong> Tüm hesaplar bloke edilebilir</li>
<li>❌ <strong>Şartları okumamak:</strong> Süresi dolan bonus çekilemez</li>
<li>❌ <strong>Yanlış oyun seçimi:</strong> Bazı bonuslar belirli oyunlarda geçerlidir</li>
</ul>
<blockquote>✅ Güncel bonus listesi için <a href="/">ana sayfamızı</a> ziyaret edin.</blockquote>"""),

        ("yatirimsiz-deneme-bonusu", "Yatırımsız Deneme Bonusu 2025 — Ücretsiz Bonus Listesi",
         "Yatırım yapmadan deneme bonusu veren siteler 2025. Kayıt olarak anında alabileceğin yatırımsız bonuslar.",
         """<h2>Yatırımsız Deneme Bonusu Nedir?</h2>
<p><strong>Yatırımsız deneme bonusu</strong>, herhangi bir para yatırmadan sırf kayıt olarak aldığın bonus türüdür. Kredi kartı, banka transferi veya herhangi bir ödeme yöntemi gerektirmez. Sadece üye ol, bonusu talep et, oyna.</p>
<h2>Yatırımsız Bonus ile Yatırım Bonusu Farkı</h2>
<table><thead><tr><th>Özellik</th><th>Yatırımsız Bonus</th><th>Yatırım Bonusu</th></tr></thead>
<tbody>
<tr><td>Para Yatırma</td><td>✅ Gerekmez</td><td>❌ Zorunlu</td></tr>
<tr><td>Risk</td><td>✅ Sıfır risk</td><td>⚠️ Yatırdığın para riskli</td></tr>
<tr><td>Bonus Miktarı</td><td>50₺–500₺</td><td>500₺–10.000₺</td></tr>
<tr><td>Çevrim Şartı</td><td>5x–15x arası</td><td>1x–30x arası</td></tr>
</tbody></table>
<h2>2025 Yatırımsız Bonus Nasıl Alınır?</h2>
<ol>
<li><strong>Site Seç:</strong> <a href="/">Sitemizden</a> yatırımsız bonus veren bir site seç</li>
<li><strong>Kayıt Ol:</strong> Ad, soyad, e-posta ve telefon ile 2 dakikada kayıt tamamla</li>
<li><strong>Bonusu Talep Et:</strong> "Promosyonlar" bölümünden yatırımsız bonusu aktifleştir</li>
<li><strong>Oyna ve Kazan:</strong> Bonusu kullan, çevrim şartını tamamla, çek</li>
</ol>
<h2>Dikkat Edilmesi Gerekenler</h2>
<ul>
<li>Her site yalnızca bir kez yatırımsız bonus verir — aynı siteye birden fazla hesap açma</li>
<li>Bonusun geçerlilik süresini kontrol et (genellikle 7–14 gün)</li>
<li>Çevrim şartını tamamlamadan para çekme talebinde bulunma</li>
</ul>
<blockquote>✅ Güncel yatırımsız bonus listesi için <a href="/">ana sayfamıza</a> göz at!</blockquote>"""),

        ("en-iyi-casino-siteleri", "En İyi Casino Siteleri 2025 — Güvenilir ve Lisanslı",
         "2025'in en iyi ve güvenilir casino siteleri. Deneme bonusu, freespin ve hızlı ödeme yapan lisanslı platformlar.",
         """<h2>En İyi Casino Siteleri 2025</h2>
<p>Türkiye'den erişilebilen <strong>en iyi casino siteleri 2025</strong> listesi. Güvenilirlik, ödeme hızı, bonus miktarı ve müşteri desteği kriterlerine göre değerlendirdik.</p>
<h2>Güvenilir Casino Sitesi Kriterleri</h2>
<h3>🛡️ Lisans</h3>
<p>Güvenilir siteler Malta Gaming Authority (MGA), UK Gambling Commission veya Curaçao eGaming lisansına sahiptir. Lisanssız sitelerden uzak dur.</p>
<h3>⚡ Ödeme Hızı</h3>
<p>Kaliteli bir casino sitesi çekim talebini 24 saat içinde işleme alır. 3 günden uzun süren siteler sorunlu olabilir.</p>
<h3>🎰 Oyun Çeşitliliği</h3>
<p>NetEnt, Pragmatic Play, Evolution Gaming gibi tanınmış sağlayıcılardan oyunlar sunan siteleri tercih et.</p>
<h3>💬 Müşteri Desteği</h3>
<p>7/24 canlı sohbet desteği sunan siteler sorunlarını anında çözer. E-posta desteği yavaş kalabilir.</p>
<h3>🎁 Bonus Kalitesi</h3>
<p>Yüksek bonus miktarına aldanma. Düşük çevrimli (5x altı) veya çevrimsiz bonuslar çok daha değerlidir.</p>
<h2>2025 Bonus Listesi</h2>
<p>Sitemizde listelenen tüm casino siteleri bu kriterlere göre değerlendirilmiş ve güvenilirliği test edilmiştir.</p>
<blockquote>✅ <a href="/">Güncel casino ve bonus listesi için tıkla →</a></blockquote>"""),

        ("sweet-bonanza", "Sweet Bonanza 2025 — Demo Oyna ve Bonus Kazan",
         "Sweet Bonanza demo oyna, özellikler, strateji ve en iyi freespin bonusları. Pragmatic Play slot rehberi.",
         """<h2>Sweet Bonanza Nedir?</h2>
<p><strong>Sweet Bonanza</strong>, Pragmatic Play tarafından geliştirilen, 6x5 ızgara üzerinde oynanan ve şeker temalı bir slot oyunudur. Geleneksel payline sistemi yerine <strong>cluster pays</strong> (küme ödeme) sistemi kullanır — 8 veya daha fazla aynı sembol herhangi bir yerde yan yana geldiğinde kazandırır.</p>
<h2>Sweet Bonanza Özellikleri</h2>
<table><thead><tr><th>Özellik</th><th>Detay</th></tr></thead>
<tbody>
<tr><td>Sağlayıcı</td><td>Pragmatic Play</td></tr>
<tr><td>Izgara</td><td>6x5 (30 sembol alanı)</td></tr>
<tr><td>RTP</td><td>%96.48</td></tr>
<tr><td>Maksimum Kazanç</td><td>21.100x bahis</td></tr>
<tr><td>Minimum Bahis</td><td>0.20₺</td></tr>
<tr><td>Özellikler</td><td>Tumble, Freespin, Çarpan</td></tr>
</tbody></table>
<h2>Tumble (Basamak) Özelliği</h2>
<p>Her kazanç sonrası kazanan semboller patlar ve yerlerine yeni semboller düşer. Bu sayede tek bir döndürme ile birden fazla kazanç elde edebilirsin. Her yeni tumble'da çarpan artmaya devam eder.</p>
<h2>Freespin Özelliği</h2>
<p>Izgara üzerinde 4 veya daha fazla lollipop (çubuklu şeker) sembolü belirirse <strong>ücretsiz döndürme</strong> moduna girersin. Freespin sırasında çarpanlar devrede olur:</p>
<ul>
<li>🍬 4 scatter → 10 freespin</li>
<li>🍬 5 scatter → 12 freespin</li>
<li>🍬 6 scatter → 15 freespin</li>
</ul>
<h2>Sweet Bonanza 2500 Versiyonu</h2>
<p>Klasik versiyonun ötesine geçen <strong>Sweet Bonanza 2500</strong>, maksimum 2500x çarpan ile devasa kazançlar sunar. Freespin sırasında çarpan zincirleri 2500x'e kadar çıkabilir.</p>
<blockquote>🎰 Sweet Bonanza benzeri demo oyun için <a href="/bonanza">buraya tıkla →</a></blockquote>
<h2>Strateji ve İpuçları</h2>
<ul>
<li><strong>Tumble özelliğini takip et:</strong> Her basamakta çarpan artar. Uzun zincirler büyük kazanç demektir.</li>
<li><strong>Freespin satın al:</strong> Bazı sitelerde bonus round doğrudan satın alınabilir.</li>
<li><strong>Düşük bahisle başla:</strong> Bankrollunu korumak için küçük bahislerle freespin bekle.</li>
</ul>
<blockquote>✅ Sweet Bonanza freespin bonusu için <a href="/">sitemizin bonus listesine bak →</a></blockquote>"""),

        ("gates-of-olympus", "Gates of Olympus 2025 — Demo Oyna, RTP ve Strateji",
         "Gates of Olympus demo oyna, özellikler, çarpanlar ve en iyi freespin bonusları. Pragmatic Play Zeus slot rehberi.",
         """<h2>Gates of Olympus Nedir?</h2>
<p><strong>Gates of Olympus</strong> (Zeus Slot), Pragmatic Play'in en popüler slot oyunudur. 6x5 ızgara, tumble mekaniği ve freespin çarpanlarıyla son derece yüksek kazanç potansiyeline sahiptir.</p>
<h2>Gates of Olympus Özellikleri</h2>
<table><thead><tr><th>Özellik</th><th>Detay</th></tr></thead>
<tbody>
<tr><td>Sağlayıcı</td><td>Pragmatic Play</td></tr>
<tr><td>Tema</td><td>Yunan Mitolojisi / Zeus</td></tr>
<tr><td>RTP</td><td>%96.50</td></tr>
<tr><td>Maksimum Kazanç</td><td>5.000x bahis</td></tr>
<tr><td>Özellikler</td><td>Tumble, Çarpan, Freespin, Ante Bet</td></tr>
<tr><td>Volatilite</td><td>Çok Yüksek</td></tr>
</tbody></table>
<h2>Tumble ve Çarpan Sistemi</h2>
<p>Her kazanç sonrası semboller patlar ve yenileri düşer. Zeus sembolü ızgaraya indiğinde rastgele çarpanlar (2x – 500x) ekler. Bu çarpanlar birikir ve freespin sırasında üst üste gelirse astronomik kazançlar mümkündür.</p>
<h2>Freespin Özellikleri</h2>
<ul>
<li>4 scatter → 15 freespin</li>
<li>5 scatter → 20 freespin</li>
<li>6 scatter → 25 freespin</li>
<li>Freespin içinde her Zeus çarpanlar katlanarak birikir</li>
<li>5.000x maksimum kazanca ulaşmak mümkün</li>
</ul>
<h2>Gates of Olympus 1000</h2>
<p><strong>Gates of Olympus 1000</strong>, klasik versiyonun geliştirilmiş halidir. Maksimum çarpan 1000x'e çıkar ve freespin sırasında çok daha büyük kazanç potansiyeli sunar.</p>
<h2>Nerede Oynayabilirim?</h2>
<p>Gates of Olympus oynamak için sitemizde listelenen casino sitelerinden birini seç. Deneme bonusu ile ücretsiz başlayabilirsin.</p>
<blockquote>✅ Gates of Olympus freespin bonusu için <a href="/">bonus listesine bak →</a></blockquote>"""),

        ("slot-oyunlari", "Slot Oyunları 2025 — En Popüler Casino Slotları",
         "2025'in en popüler slot oyunları: Sweet Bonanza, Gates of Olympus, Sugar Rush ve daha fazlası. Demo ve gerçek para rehberi.",
         """<h2>Slot Oyunları Nedir?</h2>
<p><strong>Slot oyunları</strong>, online casinoların en popüler oyun kategorisidir. Klasik meyve makinelerinden modern video slotlara kadar geniş bir yelpazede sunulur. RNG (Random Number Generator) sistemiyle her döndürme tamamen bağımsız ve rastgeledir.</p>
<h2>2025'in En Popüler Slot Oyunları</h2>
<table><thead><tr><th>Oyun</th><th>Sağlayıcı</th><th>RTP</th><th>Maks. Kazanç</th></tr></thead>
<tbody>
<tr><td>Sweet Bonanza 2500</td><td>Pragmatic Play</td><td>%96.48</td><td>2.500x</td></tr>
<tr><td>Gates of Olympus 1000</td><td>Pragmatic Play</td><td>%96.50</td><td>1.000x</td></tr>
<tr><td>Sugar Rush 1000</td><td>Pragmatic Play</td><td>%96.50</td><td>1.000x</td></tr>
<tr><td>Big Bass Bonanza</td><td>Pragmatic Play</td><td>%96.71</td><td>2.100x</td></tr>
<tr><td>Starlight Princess</td><td>Pragmatic Play</td><td>%96.50</td><td>5.000x</td></tr>
<tr><td>Book of Dead</td><td>Play'n GO</td><td>%96.21</td><td>5.000x</td></tr>
<tr><td>Wolf Gold</td><td>Pragmatic Play</td><td>%96.01</td><td>2.500x</td></tr>
</tbody></table>
<h2>Slot Terimleri Sözlüğü</h2>
<h3>🎰 RTP (Return to Player)</h3>
<p>Uzun vadede oyuncuya geri dönen para yüzdesi. %96 RTP'li bir slotta teorik olarak her 100₺'nin 96₺'si geri döner.</p>
<h3>⚡ Volatilite</h3>
<p>Kazanç sıklığı ve miktarını belirler. Yüksek volatilite = seyrek ama büyük kazanç. Düşük volatilite = sık ama küçük kazanç.</p>
<h3>💥 Tumble / Cascade</h3>
<p>Kazanan semboller patlar, yerlerine yenileri düşer. Tek döndürmede çoklu kazanç imkânı.</p>
<h3>🌀 Freespin</h3>
<p>Ücretsiz döndürme hakkı. Scatter sembollerle tetiklenir. Çoğunlukla en yüksek kazançlar freespin sırasında gelir.</p>
<h2>Demo Slot Nasıl Oynanır?</h2>
<p>Demo (ücretsiz) slot, gerçek para risklemeden oyunun mekaniklerini öğrenmeni sağlar. Sitemizden ücretsiz demo oynayabilirsin:</p>
<blockquote>🎮 <a href="/bonanza">Sweet Bonanza 2500 Demo Oyna →</a></blockquote>
<blockquote>✅ Gerçek para ile oynamak için <a href="/">bonus listesine bak →</a></blockquote>"""),

        ("pragmatic-play", "Pragmatic Play Slot Oyunları 2025 — En İyi PP Slotları",
         "Pragmatic Play slot oyunları 2025. Sweet Bonanza, Gates of Olympus, Sugar Rush ve tüm PP oyunları hakkında rehber.",
         """<h2>Pragmatic Play Nedir?</h2>
<p><strong>Pragmatic Play</strong>, dünyanın en büyük online casino yazılım sağlayıcılarından biridir. 2015 yılında kurulan şirket, 200'den fazla slot oyunu, canlı casino ve bingo ürünleri sunmaktadır. Türkiye'deki casino sitelerinin büyük çoğunluğu PP oyunlarını bünyesinde barındırır.</p>
<h2>En İyi Pragmatic Play Slotları</h2>
<h3>🍬 Sweet Bonanza Serisi</h3>
<ul>
<li><strong>Sweet Bonanza</strong> — Klasik şeker slot, %96.48 RTP, 21.100x max</li>
<li><strong>Sweet Bonanza Xmas</strong> — Noel temalı özel versiyon</li>
<li><strong>Sweet Bonanza 2500</strong> — Maksimum 2500x çarpan</li>
</ul>
<h3>⚡ Gates of Olympus Serisi</h3>
<ul>
<li><strong>Gates of Olympus</strong> — Zeus temalı, 5000x max kazanç</li>
<li><strong>Gates of Olympus 1000</strong> — Artırılmış çarpan sistemi</li>
</ul>
<h3>🍭 Sugar Rush Serisi</h3>
<ul>
<li><strong>Sugar Rush</strong> — Şeker arazi teması, tumble mekanik</li>
<li><strong>Sugar Rush 1000</strong> — 1000x max çarpan</li>
</ul>
<h3>🐟 Big Bass Serisi</h3>
<ul>
<li><strong>Big Bass Bonanza</strong> — Balık tutma teması, 2100x max</li>
<li><strong>Big Bass Splash</strong>, <strong>Big Bass Hold & Spinner</strong></li>
</ul>
<h3>🌟 Diğer Popüler PP Slotları</h3>
<ul>
<li>Starlight Princess (1000) — 5000x max kazanç</li>
<li>Wild West Gold — Kovboy teması, 2000x max</li>
<li>The Dog House — Köpek teması, Megaways versiyon</li>
<li>Book of Vikings — Viking teması, yüksek volatilite</li>
</ul>
<h2>Pragmatic Play Canlı Casino</h2>
<p>Pragmatic Play'in canlı casino bölümünde Live Roulette, Live Blackjack, Live Baccarat ve Mega Sic Bo gibi oyunlar bulunur. Gerçek krupiyelerle HD kalitesinde oynayabilirsin.</p>
<blockquote>✅ Pragmatic Play oyunları oynayabileceğin siteler için <a href="/">bonus listesine bak →</a></blockquote>"""),

        ("bahis-siteleri", "Güvenilir Bahis Siteleri 2025 — Lisanslı ve Hızlı Ödeme",
         "2025'in en güvenilir bahis siteleri listesi. Hızlı ödeme, yüksek oran ve deneme bonusu veren lisanslı platformlar.",
         """<h2>Güvenilir Bahis Sitesi Nasıl Seçilir?</h2>
<p>Türkiye'den erişilebilen yüzlerce bahis sitesi arasında güvenilir olanı bulmak önemlidir. Yanlış site seçimi para kaybına veya hesap engeline yol açabilir.</p>
<h2>Güvenilir Bahis Sitesi Kriterleri</h2>
<h3>🛡️ 1. Lisans</h3>
<p>Curaçao, Malta (MGA) veya İngiltere (UKGC) lisansına sahip siteler tercih edilmelidir. Lisans varlığı sitenin denetlendiğini gösterir.</p>
<h3>⚡ 2. Ödeme Hızı</h3>
<p>Güvenilir bahis siteleri çekim taleplerini 24 saat içinde işleme alır. Ödeme için 5+ gün bekletilen siteler riskli olabilir.</p>
<h3>🎁 3. Bonus Kalitesi</h3>
<p>Gerçekçi çevrim şartları sunan (5x–10x arası) ve çevrimsiz bonus kampanyası olan siteler daha avantajlıdır.</p>
<h3>📱 4. Mobil Uyumluluk</h3>
<p>Modern bahis siteleri mobil uygulama veya tam mobil web arayüzü sunar. iOS ve Android için uygulama varlığı artı puandır.</p>
<h3>💬 5. Müşteri Desteği</h3>
<p>7/24 canlı sohbet desteği sunan siteler sorunları anında çözer. Sadece e-posta desteği olan sitelerde yanıt günler sürebilir.</p>
<h2>Bahis Sitesi Para Yatırma Yöntemleri</h2>
<ul>
<li>💳 <strong>Kredi/Banka Kartı:</strong> Anlık, güvenli</li>
<li>🏦 <strong>Banka Havalesi:</strong> Güvenli ama yavaş</li>
<li>📱 <strong>Papara / Paycell:</strong> Hızlı ve Türkiye'de popüler</li>
<li>₿ <strong>Kripto Para:</strong> Bitcoin, USDT ile hızlı işlem</li>
</ul>
<h2>İlk Kez Bahis Sitesine Üye Olacaklar İçin</h2>
<ol>
<li>Sitemizden güvenilir bir site seç</li>
<li>Deneme bonusu ile başla — risk almadan test et</li>
<li>Küçük miktarlarla deneme yap</li>
<li>Çevrim şartlarını öğrendikten sonra daha büyük bonusları değerlendir</li>
</ol>
<blockquote>✅ Güncel güvenilir bahis siteleri listesi için <a href="/">ana sayfamıza bak →</a></blockquote>"""),

        ("bedava-spin", "Bedava Spin Veren Siteler 2025 — Ücretsiz Freespin Kodları",
         "Bedava spin veren bahis ve casino siteleri 2025. Ücretsiz freespin kodları, kayıt bonusu spin ve bedava döndürme listesi.",
         """<h2>Bedava Spin Nedir?</h2>
<p><strong>Bedava spin</strong> (ücretsiz döndürme), casino sitelerinin slot oyunlarında ücretsiz kullanabileceğin döndürme hakkıdır. Kendi paranı harcamadan slot oynayabilir ve gerçek para kazanabilirsin.</p>
<h2>Bedava Spin Nasıl Alınır?</h2>
<h3>🎯 Kayıt Bonusu ile</h3>
<p>Bir casino sitesine ilk kez üye olduğunda otomatik olarak verilen bedava spinlerdir. Para yatırma şartı olmaksızın direkt kullanılabilir.</p>
<h3>🎯 Yatırım Bonusu ile</h3>
<p>İlk para yatırımınla birlikte verilen ek spin hakkıdır. Örneğin: "100₺ yatır, 50 freespin kazan."</p>
<h3>🎯 Promosyon Kodları ile</h3>
<p>Casino siteleri zaman zaman özel promosyon kodları yayınlar. Bu kodları girerek ekstra bedava spin kazanabilirsin.</p>
<h3>🎯 Telegram Kanalları ile</h3>
<p>Anlık freespin kodu paylaşımları için Telegram kanallarını takip etmek faydalıdır.</p>
<blockquote>📲 Anlık bedava spin kodları için <a href="https://t.me/ozeloranb" target="_blank">Telegram kanalımıza katıl →</a></blockquote>
<h2>Bedava Spin Kazancı Çekilebilir mi?</h2>
<table><thead><tr><th>Spin Türü</th><th>Çekim Durumu</th></tr></thead>
<tbody>
<tr><td>Çevrimsiz bedava spin</td><td>✅ Direkt çekilebilir</td></tr>
<tr><td>Çevrimli bedava spin</td><td>⚠️ Çevrim şartı tamamlanınca</td></tr>
<tr><td>Bonus spin</td><td>⚠️ Bonus şartlarına bağlı</td></tr>
</tbody></table>
<h2>En İyi Bedava Spin Oyunları</h2>
<ul>
<li>🍬 <strong>Sweet Bonanza</strong> — Freespin sırasında çarpanlar</li>
<li>⚡ <strong>Gates of Olympus</strong> — Zeus çarpanları ile devasa kazançlar</li>
<li>📕 <strong>Book of Dead</strong> — Genişleyen semboller</li>
<li>🌟 <strong>Starlight Princess</strong> — Yüksek çarpan potansiyeli</li>
</ul>
<blockquote>✅ Bedava spin veren sitelerin güncel listesi için <a href="/">ana sayfamıza bak →</a></blockquote>"""),

        ("casino-deneme-bonusu", "Casino Deneme Bonusu 2025 — Ücretsiz Casino Bonusu",
         "Casino deneme bonusu veren siteler 2025. Kayıt bonusu, slot bonusu ve canlı casino bonusu rehberi.",
         """<h2>Casino Deneme Bonusu Nedir?</h2>
<p><strong>Casino deneme bonusu</strong>, online casino sitelerinin yeni üyelere verdiği ücretsiz oyun kredisi veya freespindir. Para yatırmadan casino oyunlarını deneyimlemeni sağlar.</p>
<h2>Casino Deneme Bonusu Türleri</h2>
<h3>🎰 Slot Deneme Bonusu</h3>
<p>Slot oyunlarında kullanmak üzere verilen nakit kredi. Popüler slot oyunlarının büyük çoğunluğunda geçerlidir.</p>
<h3>🃏 Canlı Casino Deneme Bonusu</h3>
<p>Rulet, blackjack veya bakarat gibi canlı dealer oyunlarında kullanılabilen bonus. Genellikle daha yüksek çevrim şartı içerir.</p>
<h3>🎡 Freespin (Slot Dönüşü)</h3>
<p>Belirli slot oyunlarında ücretsiz döndürme hakkı. Kazancı gerçek paraya dönüştürülebilir.</p>
<h2>Hangi Casino Bonusunu Seçmeli?</h2>
<table><thead><tr><th>Bonus Türü</th><th>En İyi Kullanım</th><th>Çevrim Zorluğu</th></tr></thead>
<tbody>
<tr><td>Çevrimsiz Bonus</td><td>Her zaman</td><td>✅ Yok</td></tr>
<tr><td>Freespin</td><td>Slot sevenler</td><td>⚠️ Düşük</td></tr>
<tr><td>Nakit Bonus</td><td>Yüksek RTP slotlar</td><td>⚠️ Orta</td></tr>
<tr><td>Canlı Casino</td><td>Deneyimliler</td><td>❌ Yüksek</td></tr>
</tbody></table>
<blockquote>✅ Tüm casino deneme bonusu listesi için <a href="/">ana sayfamıza</a> bakın!</blockquote>"""),
    ]
    for slug_p, baslik_p, meta_p, icerik_p in _PAGES:
        p = Page.query.filter_by(slug=slug_p).first()
        if not p:
            db.session.add(Page(slug=slug_p, baslik=baslik_p, meta_aciklama=meta_p, icerik=icerik_p))
        elif not p.icerik:
            p.icerik = icerik_p
            p.meta_aciklama = meta_p
    db.session.commit()
    _ek_siteleri_ekle()
    _dolgu_aktif_et()
    _betbom_link_fix()


def detect_device(ua_string):
    ua = (ua_string or "").lower()
    if any(x in ua for x in ["ipad", "tablet", "kindle"]):
        return "tablet"
    if any(x in ua for x in ["mobile", "android", "iphone", "windows phone"]):
        return "mobil"
    return "masaustu"


def hash_ip(ip):
    return hashlib.sha256((ip or "").encode()).hexdigest()[:16]


def build_redirect_url(base_url, utm_source="", utm_medium="", utm_campaign=""):
    """Affiliate URL'ye UTM parametrelerini ekle."""
    if not (utm_source or utm_medium or utm_campaign):
        return base_url
    try:
        parsed = urlparse(base_url)
        params = {}
        if utm_source:   params["utm_source"]   = utm_source
        if utm_medium:   params["utm_medium"]   = utm_medium
        if utm_campaign: params["utm_campaign"] = utm_campaign
        sep = "&" if "?" in base_url else "?"
        return base_url + sep + urlencode(params)
    except Exception:
        return base_url


def get_active_link(site):
    """Siteye ait aktif linki döndür: global override varsa onu kullan."""
    override = LinkKural.query.filter_by(aktif=True, global_override=True).first()
    if override:
        return build_redirect_url(
            override.hedef_url,
            override.utm_source, override.utm_medium, override.utm_campaign
        )
    return site.affiliate_link or url_for("index")  # link henüz girilmemişse ana sayfa


def geolocate_ip(ip):
    """ip-api.com ile ücretsiz konum tespiti. (45 req/dk limit, lokal/özel IP'leri atlar)"""
    try:
        if not ip or ip.startswith(("127.", "10.", "192.168.", "::1")):
            return "", ""
        url = f"http://ip-api.com/json/{ip}?fields=status,city,country&lang=tr"
        with _urllib_req.urlopen(url, timeout=2) as resp:
            data = json.loads(resp.read().decode())
            if data.get("status") == "success":
                return data.get("city", ""), data.get("country", "")
    except Exception:
        pass
    return "", ""


def ip_kismi(ip):
    """IP'nin son oktetini gizle: 85.123.45.67 → 85.123.45.xxx"""
    try:
        parts = ip.split(".")
        if len(parts) == 4:
            return ".".join(parts[:3]) + ".xxx"
    except Exception:
        pass
    return ""


def log_click(site_id, kaynak="site"):
    try:
        ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
        ua = request.user_agent.string if request.user_agent else ""
        click = Click(
            site_id=site_id,
            kaynak=kaynak,
            user_agent=ua[:300],
            ip_hash=hash_ip(ip),
            ip_kismi=ip_kismi(ip),
            referer=request.referrer[:500] if request.referrer else "",
            cihaz=detect_device(ua),
        )
        db.session.add(click)
        db.session.commit()
        click_id = click.id

        # Geolocation'ı arka planda yap (redirect'i yavaşlatmasın)
        def _geo():
            try:
                sehir, ulke = geolocate_ip(ip)
                if sehir or ulke:
                    with app.app_context():
                        c = Click.query.get(click_id)
                        if c:
                            c.sehir = sehir
                            c.ulke = ulke
                            db.session.commit()
            except Exception:
                pass
        threading.Thread(target=_geo, daemon=True).start()

    except Exception as e:
        db.session.rollback()
        app.logger.error(f"log_click hata — site_id={site_id}: {e}")


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def save_uploaded_logo(file):
    if file and file.filename and allowed_file(file.filename):
        ext = file.filename.rsplit(".", 1)[1].lower()
        filename = f"{uuid.uuid4().hex}.{ext}"
        os.makedirs(UPLOAD_FOLDER, exist_ok=True)
        file.save(os.path.join(UPLOAD_FOLDER, filename))
        return f"/static/uploads/{filename}"
    return None


@app.route("/r/<int:site_id>")
def redirect_by_id(site_id):
    """ID ile yönlendirme — slug olmasa bile tıklanma sayar."""
    site = Site.query.filter_by(id=site_id, aktif=True).first()
    if not site:
        return redirect(url_for("index"))
    kaynak = request.args.get("k", "site")
    log_click(site.id, kaynak)
    return redirect(get_active_link(site))


@app.route("/api/stats")
def api_stats():
    from sqlalchemy import func
    bugun = datetime.datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    sites = Site.query.filter_by(aktif=True).order_by(Site.sira).all()
    site_data = []
    for s in sites:
        total = Click.query.filter_by(site_id=s.id).count()
        today = Click.query.filter_by(site_id=s.id).filter(Click.tarih >= bugun).count()
        site_data.append({"id": s.id, "name": s.name, "total": total, "today": today})
    son = db.session.query(Click, Site).join(Site, Click.site_id == Site.id).order_by(Click.tarih.desc()).limit(10).all()
    son_list = []
    for c, s in son:
        dakika_once = int((datetime.datetime.utcnow() - c.tarih).total_seconds() / 60)
        son_list.append({"site": s.name, "cihaz": c.cihaz or "masaustu", "dakika": dakika_once, "sehir": c.sehir or ""})
    return jsonify({
        "toplam": Click.query.count(),
        "bugun": Click.query.filter(Click.tarih >= bugun).count(),
        "aktif_kullanici": db.session.query(func.count(func.distinct(Click.ip_hash))).filter(Click.tarih >= bugun).scalar() or 0,
        "siteler": site_data,
        "son_tiklamalar": son_list,
    })


@app.route("/debug-click/<int:site_id>")
def debug_click(site_id):
    """Geçici debug — tıklama kaydının çalışıp çalışmadığını test eder."""
    site = Site.query.filter_by(id=site_id).first()
    if not site:
        return jsonify({"hata": "site bulunamadı", "id": site_id}), 404
    onceki = Click.query.filter_by(site_id=site_id).count()
    log_click(site_id, "debug")
    sonraki = Click.query.filter_by(site_id=site_id).count()
    return jsonify({
        "site": site.name,
        "onceki_tiklanma": onceki,
        "sonraki_tiklanma": sonraki,
        "kayit_eklendi": sonraki > onceki,
    })


@app.route("/git/<slug>")
@app.route("/go/<slug>")
@app.route("/<slug>")
def kisa_link(slug):
    if slug in ("admin", "static", "favicon.ico", "robots.txt", "sayfa"):
        return redirect(url_for("index"))
    site = Site.query.filter_by(slug=slug, aktif=True).first()
    if not site:
        return redirect(url_for("index"))
    kaynak = request.args.get("k", "site")
    log_click(site.id, kaynak)
    return redirect(get_active_link(site))


@app.route("/robots.txt")
def robots_txt():
    content = """User-agent: *
Allow: /
Disallow: /admin/
Disallow: /git/

Sitemap: https://denemebonusunuz.xyz/sitemap.xml
"""
    return content, 200, {"Content-Type": "text/plain"}


@app.route("/sitemap.xml")
def sitemap_xml():
    from flask import make_response
    import datetime
    sites = Site.query.filter_by(aktif=True).all()
    pages = Page.query.all()
    base = "https://denemebonusunuz.xyz"
    today = datetime.date.today().isoformat()

    # Önemli slug'lar için öncelik haritası
    HIGH_PRIORITY_SLUGS = {
        "cevrimsiz-deneme-bonusu", "freespin-veren-siteler",
        "kayip-bonusu", "deneme-bonusu-nasil-alinir",
        "yatirimsiz-deneme-bonusu", "en-iyi-casino-siteleri",
        "casino-deneme-bonusu", "bonus-rehberi",
        "sweet-bonanza", "gates-of-olympus", "slot-oyunlari",
        "pragmatic-play", "bahis-siteleri", "bedava-spin",
    }

    urls = []
    # Ana sayfa
    urls.append(f"""  <url>
    <loc>{base}/</loc>
    <changefreq>daily</changefreq>
    <priority>1.0</priority>
    <lastmod>{today}</lastmod>
  </url>""")

    # İçerik sayfaları
    for page in pages:
        page_date = page.guncellendi.date().isoformat() if page.guncellendi else today
        priority = "0.9" if page.slug in HIGH_PRIORITY_SLUGS else "0.7"
        urls.append(f"""  <url>
    <loc>{base}/sayfa/{page.slug}</loc>
    <changefreq>weekly</changefreq>
    <priority>{priority}</priority>
    <lastmod>{page_date}</lastmod>
  </url>""")

    # Site inceleme sayfaları
    for site in sites:
        if site.slug:
            urls.append(f"""  <url>
    <loc>{base}/incele/{site.slug}</loc>
    <changefreq>weekly</changefreq>
    <priority>0.8</priority>
    <lastmod>{today}</lastmod>
  </url>""")

    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
{chr(10).join(urls)}
</urlset>"""

    resp = make_response(xml)
    resp.headers["Content-Type"] = "application/xml"
    return resp


@app.route("/")
def index():
    from sqlalchemy import func
    sites = Site.query.filter_by(aktif=True).order_by(Site.sira).all()
    vip = [s for s in sites if s.kategori == "vip"]
    diger = [s for s in sites if s.kategori != "vip"]
    cfg = get_settings()
    return render_template("index.html", vip_sites=vip, diger_sites=diger, cfg=cfg)


@app.route("/hesapla")
def hesapla():
    cfg = get_settings()
    return render_template("hesapla.html", cfg=cfg)


# --- Admin ---
@app.route("/admin", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        if request.form.get("password") == ADMIN_PASSWORD:
            session["admin"] = True
            return redirect(url_for("admin_panel"))
        flash("Şifre yanlış!")
    return render_template("admin/login.html")


@app.route("/admin/panel")
def admin_panel():
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    sites = Site.query.order_by(Site.sira).all()
    site_clicks = dict(db.session.query(Click.site_id, db.func.count(Click.id)).group_by(Click.site_id).all())
    return render_template("admin/panel.html", site_clicks=site_clicks, sites=sites)


@app.route("/admin/site/ekle", methods=["POST"])
def admin_site_ekle():
    if not session.get("admin"):
        return redirect(url_for("admin_login"))

    logo_url = ""
    if "logo_file" in request.files:
        uploaded = save_uploaded_logo(request.files["logo_file"])
        if uploaded:
            logo_url = uploaded
    if not logo_url:
        logo_url = request.form.get("logo_url", "")

    popup_gorsel = ""
    if "popup_file" in request.files:
        uploaded = save_uploaded_logo(request.files["popup_file"])
        if uploaded:
            popup_gorsel = uploaded
    if not popup_gorsel:
        popup_gorsel = request.form.get("popup_gorsel", "")

    slug_val = request.form.get("slug", "").strip().lower() or None

    site = Site(
        name=request.form["name"],
        logo_url=logo_url,
        bonus_text=request.form["bonus_text"],
        affiliate_link=request.form["affiliate_link"],
        kategori=request.form["kategori"],
        aktif="aktif" in request.form,
        sira=int(request.form.get("sira", 0)),
        popup_gorsel=popup_gorsel,
        slug=slug_val,
    )
    db.session.add(site)
    db.session.commit()
    flash("✅ Site başarıyla eklendi!")
    return redirect(url_for("admin_panel"))


@app.route("/admin/site/duzenle/<int:site_id>", methods=["GET", "POST"])
def admin_site_duzenle(site_id):
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    site = Site.query.get_or_404(site_id)

    if request.method == "POST":
        site.name = request.form["name"]
        site.bonus_text = request.form["bonus_text"]
        site.affiliate_link = request.form["affiliate_link"]
        site.kategori = request.form["kategori"]
        site.aktif = "aktif" in request.form
        site.sira = int(request.form.get("sira", 0))

        if "logo_file" in request.files:
            uploaded = save_uploaded_logo(request.files["logo_file"])
            if uploaded:
                site.logo_url = uploaded

        logo_url_input = request.form.get("logo_url", "").strip()
        if logo_url_input:
            site.logo_url = logo_url_input

        if "popup_file" in request.files:
            uploaded = save_uploaded_logo(request.files["popup_file"])
            if uploaded:
                site.popup_gorsel = uploaded

        popup_gorsel_input = request.form.get("popup_gorsel", "").strip()
        if popup_gorsel_input:
            site.popup_gorsel = popup_gorsel_input

        slug_input = request.form.get("slug", "").strip().lower()
        if slug_input:
            site.slug = slug_input

        db.session.commit()
        flash("✅ Site güncellendi!")
        return redirect(url_for("admin_panel"))

    return render_template("admin/duzenle.html", site=site)


@app.route("/admin/tiklama-listesi")
def admin_tiklama_listesi():
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    sayfa = request.args.get("sayfa", 1, type=int)
    site_filtre = request.args.get("site_id", 0, type=int)
    kaynak_filtre = request.args.get("kaynak", "")
    per_page = 50

    q = Click.query.order_by(Click.tarih.desc())
    if site_filtre:
        q = q.filter(Click.site_id == site_filtre)
    if kaynak_filtre:
        q = q.filter(Click.kaynak == kaynak_filtre)

    toplam = q.count()
    tiklamalar = q.offset((sayfa - 1) * per_page).limit(per_page).all()
    sites = Site.query.order_by(Site.sira).all()
    site_map = {s.id: s for s in sites}

    # Benzersiz kaynaklar (filtre için)
    from sqlalchemy import distinct as _distinct
    kaynaklar = [r[0] for r in db.session.query(_distinct(Click.kaynak)).all() if r[0]]

    return render_template(
        "admin/tiklama_listesi.html",
        tiklamalar=tiklamalar,
        site_map=site_map,
        sites=sites,
        kaynaklar=sorted(kaynaklar),
        sayfa=sayfa,
        per_page=per_page,
        toplam=toplam,
        site_filtre=site_filtre,
        kaynak_filtre=kaynak_filtre,
    )


@app.route("/admin/istatistikler")
def admin_istatistikler():
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    from sqlalchemy import func, case, distinct
    from urllib.parse import urlparse as _up
    now = datetime.datetime.utcnow()
    dt_bugun = datetime.datetime(now.year, now.month, now.day)
    dt_hafta = now - datetime.timedelta(days=7)
    dt_30 = now - datetime.timedelta(days=30)
    c_bugun = func.sum(case((Click.tarih >= dt_bugun, 1), else_=0))
    c_hafta = func.sum(case((Click.tarih >= dt_hafta, 1), else_=0))
    c_tekil = func.count(distinct(case((Click.ip_hash != "", Click.ip_hash), else_=None)))

    # Tek sorgu: genel özet
    row = db.session.query(func.count(Click.id), c_bugun, c_hafta, c_tekil).one()
    g = {"toplam": row[0] or 0, "bugun": int(row[1] or 0), "hafta": int(row[2] or 0), "tekil": row[3] or 0}

    # Tek sorgu: site bazlı özet
    per_site = {r[0]: r for r in db.session.query(
        Click.site_id, func.count(Click.id), c_bugun, c_hafta, c_tekil
    ).group_by(Click.site_id).all()}
    stats = []
    for site in Site.query.order_by(Site.sira).all():
        r = per_site.get(site.id)
        stats.append({"site": site, "toplam": r[1] if r else 0, "bugun": int(r[2] or 0) if r else 0,
                      "hafta": int(r[3] or 0) if r else 0, "tekil": r[4] if r else 0})
    stats.sort(key=lambda x: -x["toplam"])

    # Son 14 gün (tek sorgu)
    dt_14 = dt_bugun - datetime.timedelta(days=13)
    gun_rows = db.session.query(func.date(Click.tarih), func.count(Click.id)).filter(
        Click.tarih >= dt_14).group_by(func.date(Click.tarih)).all()
    gun_map = {str(r[0])[:10]: r[1] for r in gun_rows}
    gunluk = []
    for i in range(13, -1, -1):
        d = (dt_bugun - datetime.timedelta(days=i)).date()
        gunluk.append({"gun": d.strftime("%d/%m"), "sayi": gun_map.get(d.isoformat(), 0)})

    def top(col, limit, extra=None):
        q = db.session.query(col, func.count(Click.id)).filter(Click.tarih >= dt_30, col != "", col.isnot(None))
        return q.group_by(col).order_by(func.count(Click.id).desc()).limit(limit).all()
    kaynak = [(k or "site", c) for k, c in top(Click.kaynak, 10)]
    cihaz = top(Click.cihaz, 5)
    sehir = top(Click.sehir, 10)
    dom = {}
    for ref, cnt in top(Click.referer, 100):
        try:
            d = (_up(ref).netloc or ref.split("/")[0]).replace("www.", "").lower()
        except Exception:
            d = ref[:40]
        dom[d] = dom.get(d, 0) + cnt
    referer = sorted(dom.items(), key=lambda x: -x[1])[:10]

    return render_template("admin/istatistikler.html", g=g, stats=stats, gunluk=gunluk,
                           kaynak=kaynak, cihaz=cihaz, sehir=sehir, referer=referer)

# ─── LİNK YÖNETİCİSİ ────────────────────────────────────────────────────────

@app.route("/admin/linkler")
def admin_linkler():
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    kurallar = LinkKural.query.order_by(LinkKural.id.desc()).all()
    sites = Site.query.order_by(Site.sira).all()
    global_override = LinkKural.query.filter_by(aktif=True, global_override=True).first()
    site_clicks = dict(db.session.query(Click.site_id, db.func.count(Click.id)).group_by(Click.site_id).all())
    return render_template("admin/linkler.html", site_clicks=site_clicks, kurallar=kurallar, sites=sites, global_override=global_override)


@app.route("/admin/linkler/ekle", methods=["POST"])
def admin_link_ekle():
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    global_ov = "global_override" in request.form
    # global override aktifse diğerlerini kapat
    if global_ov:
        LinkKural.query.filter_by(global_override=True).update({"aktif": False})
        db.session.commit()
    kural = LinkKural(
        ad=request.form["ad"],
        hedef_url=request.form["hedef_url"],
        aktif="aktif" in request.form,
        global_override=global_ov,
        utm_source=request.form.get("utm_source",""),
        utm_medium=request.form.get("utm_medium",""),
        utm_campaign=request.form.get("utm_campaign",""),
        aciklama=request.form.get("aciklama",""),
    )
    db.session.add(kural)
    db.session.commit()
    flash("✅ Link kuralı eklendi!")
    return redirect(url_for("admin_linkler"))


@app.route("/admin/linkler/toggle/<int:kid>")
def admin_link_toggle(kid):
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    kural = LinkKural.query.get_or_404(kid)
    if not kural.aktif and kural.global_override:
        # global override açılıyorsa diğerlerini kapat
        LinkKural.query.filter_by(global_override=True).update({"aktif": False})
    kural.aktif = not kural.aktif
    db.session.commit()
    flash(f"{'✅ Aktif' if kural.aktif else '⏸ Pasif'} yapıldı: {kural.ad}")
    return redirect(url_for("admin_linkler"))


@app.route("/admin/linkler/sil/<int:kid>")
def admin_link_sil(kid):
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    kural = LinkKural.query.get_or_404(kid)
    db.session.delete(kural)
    db.session.commit()
    flash("🗑️ Link kuralı silindi.")
    return redirect(url_for("admin_linkler"))


@app.route("/admin/linkler/toplu-guncelle", methods=["POST"])
def admin_link_toplu():
    """Tüm sitelerin affiliate_link'ini tek seferde değiştir."""
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    yeni_link = request.form.get("yeni_link","").strip()
    if yeni_link:
        Site.query.update({"affiliate_link": yeni_link})
        db.session.commit()
        flash(f"✅ {Site.query.count()} sitenin affiliate linki güncellendi!")
    return redirect(url_for("admin_linkler"))


@app.route("/admin/linkler/api/clicks")
def admin_clicks_api():
    """Son 30 günlük günlük click verisi (JSON) — grafik için."""
    if not session.get("admin"):
        return jsonify({"error": "unauthorized"}), 401
    from sqlalchemy import func
    son30 = datetime.datetime.utcnow() - datetime.timedelta(days=30)
    rows = db.session.query(
        func.date(Click.tarih).label("gun"),
        func.count(Click.id).label("sayi")
    ).filter(Click.tarih >= son30).group_by(func.date(Click.tarih)).order_by("gun").all()
    return jsonify([{"tarih": str(r.gun), "sayi": r.sayi} for r in rows])


@app.route("/admin/toplu-ekle")
def admin_toplu_ekle():
    if not session.get("admin"):
        return redirect(url_for("admin_login"))

    B = "/static/images/bonus"
    siteler = [
        {"name": "Betzula",        "bonus_text": "500 Freespin Deneme Bonusu İle Oynamaya Başla",              "logo_url": B+"/betzula-bonus.webp",   "popup_gorsel": B+"/betzula-bonus.webp",  "affiliate_link": "https://cutt.rest/btb-00036-denemebonus", "kategori": "guvenilir", "sira": 2,  "slug": "betzula"},
        {"name": "Zenbet",         "bonus_text": "İlk Yatırıma Özel 100 Freespin Ve %20 Kayıp Bonusu",        "logo_url": B+"/zenbet-bonus.webp",    "popup_gorsel": B+"/zenbet-bonus.webp",   "affiliate_link": "https://cutt.rest/btb-00036-denemebonus", "kategori": "guvenilir", "sira": 3,  "slug": "zenbet"},
        {"name": "Atlasbet",       "bonus_text": "Üçlü Spor Yatırım Bonusu | %15 · 2x Çevrim · Maks 10.000₺","logo_url": B+"/atlasbet-bonus.webp",  "popup_gorsel": B+"/atlasbet-bonus.webp", "affiliate_link": "https://cutt.rest/btb-00036-denemebonus", "kategori": "guvenilir", "sira": 4,  "slug": "atlasbet"},
        {"name": "Bahisfair",      "bonus_text": "İlk 3 Yatırıma Özel %300 İade Bonusu | 1x Çevrim",          "logo_url": B+"/bahisfair-bonus.webp", "popup_gorsel": B+"/bahisfair-bonus.webp","affiliate_link": "https://cutt.rest/btb-00036-denemebonus", "kategori": "guvenilir", "sira": 5,  "slug": "bahisfair"},
        {"name": "Luxbet",         "bonus_text": "İlk Yatırım X3 Bonusu | %200 · 30x Çevrim · Maks 10.000₺", "logo_url": B+"/luxbet-bonus.webp",    "popup_gorsel": B+"/luxbet-bonus.webp",   "affiliate_link": "https://cutt.rest/btb-00036-denemebonus", "kategori": "guvenilir", "sira": 6,  "slug": "luxbet"},
        {"name": "Gameofbet",      "bonus_text": "10.000₺ Çekim İmkanlı Nakit Deneme Bonusu | Çevrimsiz",    "logo_url": B+"/gameofbet-bonus.webp", "popup_gorsel": B+"/gameofbet-bonus.webp","affiliate_link": "https://cutt.rest/btb-00036-denemebonus", "kategori": "sevilen",   "sira": 7,  "slug": "gameofbet"},
        {"name": "Zenbet VIP",     "bonus_text": "İlk 3 Yatırıma Özel %300 Çevrimsiz Bonusu | Maks 4.500₺", "logo_url": B+"/zenbet-bonus.webp",    "popup_gorsel": B+"/zenbet-bonus.webp",   "affiliate_link": "https://cutt.rest/btb-00036-denemebonus", "kategori": "sevilen",   "sira": 8,  "slug": "zenbet-vip"},
        {"name": "Bahisfair Spor", "bonus_text": "500 TL Deneme Bonusu Ve 100 Freebet | Çevrimsiz · Maks 500₺","logo_url": B+"/bahisfair-bonus.webp","popup_gorsel": B+"/bahisfair-bonus.webp","affiliate_link": "https://cutt.rest/btb-00036-denemebonus", "kategori": "sevilen",   "sira": 9,  "slug": "bahisfair-spor"},
        {"name": "Luxbet Freespin","bonus_text": "500 Freespin Deneme Bonusu | 1x Çevrim · Maks 1.000₺",     "logo_url": B+"/luxbet-bonus.webp",    "popup_gorsel": B+"/luxbet-bonus.webp",   "affiliate_link": "https://cutt.rest/btb-00036-denemebonus", "kategori": "sevilen",   "sira": 10, "slug": "luxbet-freespin"},
    ]

    eklenen = 0
    for s in siteler:
        try:
            mevcut_name = Site.query.filter_by(name=s["name"]).first()
            mevcut_slug = Site.query.filter_by(slug=s.get("slug")).first() if s.get("slug") else None
            if not mevcut_name and not mevcut_slug:
                yeni = Site(**s)
                db.session.add(yeni)
                db.session.flush()
                eklenen += 1
        except Exception as e:
            db.session.rollback()
            print(f"Site eklenemedi {s.get('name')}: {e}")
            continue

    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        flash(f"⚠️ Hata: {e}")
        return redirect(url_for("admin_panel"))

    flash(f"✅ {eklenen} site eklendi!")
    return redirect(url_for("admin_panel"))


@app.route("/admin/site/sil/<int:site_id>")
def admin_site_sil(site_id):
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    site = Site.query.get_or_404(site_id)
    db.session.delete(site)
    db.session.commit()
    flash("🗑️ Site silindi.")
    return redirect(url_for("admin_panel"))


@app.route("/sayfa/<slug>")
def sayfa(slug):
    page = Page.query.filter_by(slug=slug, aktif=True).first_or_404()
    cfg = get_settings()
    return render_template("sayfa.html", page=page, cfg=cfg)


@app.route("/incele/<slug>")
def site_incele(slug):
    """Her site için ayrı SEO sayfası — /incele/betbom gibi"""
    site = Site.query.filter_by(slug=slug, aktif=True).first_or_404()
    diger_siteler = Site.query.filter_by(aktif=True).filter(Site.id != site.id).order_by(Site.sira).limit(6).all()
    cfg = get_settings()
    return render_template("site_incele.html", site=site, diger_siteler=diger_siteler, cfg=cfg)


@app.route("/admin/sayfalar")
def admin_sayfalar():
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    pages = Page.query.order_by(Page.id).all()
    return render_template("admin/sayfalar.html", pages=pages)


@app.route("/admin/sayfa/ekle", methods=["GET", "POST"])
def admin_sayfa_ekle():
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    if request.method == "POST":
        slug_v = request.form.get("slug", "").strip().lower()
        page = Page(
            slug=slug_v,
            baslik=request.form["baslik"],
            icerik=request.form.get("icerik", ""),
            meta_aciklama=request.form.get("meta_aciklama", ""),
            aktif="aktif" in request.form,
        )
        db.session.add(page)
        db.session.commit()
        flash("✅ Sayfa oluşturuldu!")
        return redirect(url_for("admin_sayfalar"))
    return render_template("admin/sayfa_duzenle.html", page=None)


@app.route("/admin/sayfa/duzenle/<int:page_id>", methods=["GET", "POST"])
def admin_sayfa_duzenle(page_id):
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    page = Page.query.get_or_404(page_id)
    if request.method == "POST":
        page.baslik = request.form["baslik"]
        page.slug = request.form.get("slug", page.slug).strip().lower()
        page.icerik = request.form.get("icerik", "")
        page.meta_aciklama = request.form.get("meta_aciklama", "")
        page.aktif = "aktif" in request.form
        page.guncellendi = __import__("datetime").datetime.utcnow()
        db.session.commit()
        flash("✅ Sayfa güncellendi!")
        return redirect(url_for("admin_sayfalar"))
    return render_template("admin/sayfa_duzenle.html", page=page)


@app.route("/admin/sayfa/sil/<int:page_id>")
def admin_sayfa_sil(page_id):
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    page = Page.query.get_or_404(page_id)
    db.session.delete(page)
    db.session.commit()
    flash("🗑️ Sayfa silindi.")
    return redirect(url_for("admin_sayfalar"))


@app.route("/admin/tasarim", methods=["GET", "POST"])
def admin_tasarim():
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    if request.method == "POST":
        for key in SETTING_DEFAULTS:
            val = request.form.get(key, "")
            row = Setting.query.get(key)
            if row:
                row.value = val
            else:
                db.session.add(Setting(key=key, value=val))
        db.session.commit()
        flash("✅ Tasarım ayarları kaydedildi!")
        return redirect(url_for("admin_tasarim"))
    cfg = get_settings()
    return render_template("admin/tasarim.html", cfg=cfg)


# ─── TELEGRAM IMPORT (DB tabanlı) ───────────────────────────────────────────


@app.route("/admin/import")
def admin_import():
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    bekleyenler = ImportQueue.query.filter_by(durum="bekliyor").order_by(ImportQueue.id.desc()).all()
    onaylananlar = ImportQueue.query.filter_by(durum="onaylandi").order_by(ImportQueue.id.desc()).limit(20).all()
    toplam = ImportQueue.query.count()
    return render_template("admin/import.html",
                           bekleyenler=bekleyenler,
                           onaylananlar=onaylananlar,
                           toplam=toplam)


@app.route("/admin/import/onayla/<int:kayit_id>", methods=["POST"])
def admin_import_onayla(kayit_id):
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    kayit = ImportQueue.query.get_or_404(kayit_id)
    site_adi       = request.form.get("site_adi", kayit.site_adi_tahmini).strip()
    bonus_text     = request.form.get("bonus_text", "").strip()
    kategori       = request.form.get("kategori", "guvenilir")
    affiliate_link = request.form.get("affiliate_link", kayit.affiliate_link).strip()
    logo_url       = request.form.get("logo_url", kayit.gorsel_url).strip()
    slug_val       = request.form.get("slug", "").strip().lower() or None

    if not site_adi or not affiliate_link:
        flash("⚠️ Site adı ve affiliate link zorunlu.")
        return redirect(url_for("admin_import"))

    if slug_val and Site.query.filter_by(slug=slug_val).first():
        slug_val = slug_val + "-2"

    site = Site(
        name=site_adi, logo_url=logo_url,
        bonus_text=bonus_text or f"{site_adi} Deneme Bonusu",
        affiliate_link=affiliate_link, kategori=kategori,
        aktif=True, sira=Site.query.count() + 1, slug=slug_val,
    )
    db.session.add(site)
    kayit.durum = "onaylandi"
    db.session.commit()
    flash(f"✅ {site_adi} siteye eklendi!")
    return redirect(url_for("admin_import"))


@app.route("/admin/import/reddet/<int:kayit_id>")
def admin_import_reddet(kayit_id):
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    kayit = ImportQueue.query.get_or_404(kayit_id)
    kayit.durum = "reddedildi"
    db.session.commit()
    flash("🗑️ Kayıt reddedildi.")
    return redirect(url_for("admin_import"))


@app.route("/admin/import/api/push", methods=["POST"])
def admin_import_api_push():
    """Scraper bu endpoint'e POST ederek DB'ye kayıt ekler."""
    if request.headers.get("X-Import-Secret", "") != os.getenv("IMPORT_SECRET", "import-secret-2024"):
        return jsonify({"error": "unauthorized"}), 401
    try:
        kayitlar = request.get_json(force=True)
        if not isinstance(kayitlar, list):
            return jsonify({"error": "list bekleniyor"}), 400
        eklendi = 0
        for k in kayitlar:
            if not ImportQueue.query.filter_by(grup_id=k.get("grup_id",0), mesaj_id=k.get("mesaj_id",0)).first():
                db.session.add(ImportQueue(
                    grup_id=k.get("grup_id",0), grup_adi=k.get("grup_adi",""),
                    mesaj_id=k.get("mesaj_id",0), tarih=k.get("tarih",""),
                    metin=k.get("metin",""), affiliate_link=k.get("affiliate_link",""),
                    tum_linkler=json.dumps(k.get("tum_linkler",[]), ensure_ascii=False),
                    gorsel_url=k.get("gorsel_url",""), site_adi_tahmini=k.get("site_adi_tahmini",""),
                    durum="bekliyor",
                ))
                eklendi += 1
        db.session.commit()
        return jsonify({"ok": True, "eklendi": eklendi})
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500


@app.route("/admin/import/temizle")
def admin_import_temizle():
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    ImportQueue.query.filter(ImportQueue.durum != "bekliyor").delete()
    db.session.commit()
    flash("✅ Onaylanan/reddedilen kayıtlar temizlendi.")
    return redirect(url_for("admin_import"))

@app.route("/admin/cikis")
def admin_cikis():
    session.pop("admin", None)
    return redirect(url_for("admin_login"))


@app.route("/admin/logo-fix")
def admin_logo_fix():
    """Tek seferlik logo URL düzeltme — çalıştırıldıktan sonra kaldırılabilir."""
    if not session.get("admin"):
        return redirect(url_for("admin_login"))
    LOGO_MAP = {
        "Betbom":        "/static/logos/betbom.png",
        "EPİKBAHİS":     "/static/logos/epikbahis.jpg",
        "Pusula":        "/static/logos/pusula.jpg",
        "BETCİO":        "/static/logos/betcio.jpg",
        "BetOffice":     "/static/logos/betoffice.jpg",
        "CasinoMilyon":  "/static/logos/casinomilyon.jpg",
        "ARTEMİS":       "/static/logos/artemis.jpg",
        "HızlıCasino":   "/static/logos/hizlicasino.jpg",
        "Tambet":        "/static/logos/tambet.jpg",
    }
    updated = []
    skipped = []
    for name, url in LOGO_MAP.items():
        site = Site.query.filter(Site.name.ilike(name)).first()
        if not site:
            site = Site.query.filter(Site.name.ilike(f"%{name}%")).first()
        if site:
            old = site.logo_url or ""
            if old.startswith("/static/images/") or old == "":
                site.logo_url = url
                updated.append(f"✅ {site.name} → {url}")
            else:
                skipped.append(f"⏭ {site.name} — zaten dış URL: {old[:60]}")
        else:
            skipped.append(f"❌ '{name}' — veritabanında bulunamadı")
    db.session.commit()
    lines = "\n".join(updated + skipped)
    return f"<pre style='background:#0a1020;color:#e2e8f0;padding:24px;font-size:14px'>{lines}\n\n<a href='/admin/istatistikler' style='color:#60a5fa'>← Geri dön</a></pre>"


@app.route("/game-img/<filename>")
def game_img_proxy(filename):
    import urllib.request as _ur
    from flask import Response
    allowed = {"webp","gif","svg","jpg","jpeg","png"}
    ext = filename.rsplit(".",1)[-1].lower() if "." in filename else ""
    if ext not in allowed:
        return "", 404
    url = f"https://www.betbom195.com/content/images/casino/icon3/{filename}"
    try:
        req = _ur.Request(url, headers={
            "User-Agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0",
            "Referer":"https://www.betbom195.com/",
            "Accept":"image/webp,image/apng,image/*,*/*;q=0.8",
        })
        with _ur.urlopen(req, timeout=8) as r:
            data=r.read(); ct=r.headers.get("Content-Type",f"image/{ext}")
        resp=Response(data,content_type=ct)
        resp.headers["Cache-Control"]="public, max-age=604800"
        return resp
    except Exception:
        return "", 404


OYUN_CONFIGS = {
    "sweet-bonanza-2500":{"ad":"Sweet Bonanza 2500","semboller":["🍬","🍭","🍓","🍇","🍊","💎","⭐","🍑"],"renk1":"#1a0030","renk2":"#3d0066","vurgu":"#ff69b4","kazan_sembol":"💎"},
    "sugar-rush-1000":{"ad":"Sugar Rush 1000","semboller":["🍭","🍬","🎂","🍰","🧁","🍫","⭐","💎"],"renk1":"#200020","renk2":"#500050","vurgu":"#ff4da6","kazan_sembol":"💎"},
    "fortune-empire":{"ad":"Fortune Empire","semboller":["🪙","🐉","🏮","💰","🎋","⛩️","💎","🍀"],"renk1":"#1a0a00","renk2":"#3d1500","vurgu":"#ffd700","kazan_sembol":"🪙"},
    "fury-of-anubis":{"ad":"Fury of Anubis","semboller":["🏺","👁️","🐍","🦅","⚱️","🌙","💎","⭐"],"renk1":"#0a0a00","renk2":"#1a1500","vurgu":"#c8a000","kazan_sembol":"👁️"},
    "bon-bon":{"ad":"Bon Bon","semboller":["🍬","🍭","🎀","🌸","🍡","💜","💎","⭐"],"renk1":"#1a0020","renk2":"#350040","vurgu":"#cc44ff","kazan_sembol":"💎"},
    "vadinin-kurtlari":{"ad":"Vadinin Kurtları","semboller":["🐺","🌲","🦌","🏔️","🌕","❄️","💎","⭐"],"renk1":"#001a0a","renk2":"#003015","vurgu":"#44cc88","kazan_sembol":"🐺"},
    "rede-juu":{"ad":"Rede Juu","semboller":["🐠","🐟","🦈","🐙","🦑","🌊","💎","⭐"],"renk1":"#001020","renk2":"#002040","vurgu":"#00aaff","kazan_sembol":"🐠"},
    "money-tree":{"ad":"Money Tree","semboller":["🌳","🍀","🪙","💵","💰","🎰","💎","⭐"],"renk1":"#001500","renk2":"#002800","vurgu":"#00cc44","kazan_sembol":"💰"},
    "40-money-tree-lucky-coin":{"ad":"40 Money Tree","semboller":["🪙","💵","🍀","🌳","💰","🎯","💎","⭐"],"renk1":"#101500","renk2":"#202800","vurgu":"#ccdd00","kazan_sembol":"🪙"},
    "ronaldinho-da-sorte":{"ad":"Ronaldinho Da Sorte","semboller":["⚽","🏆","🥇","👟","🌟","🎽","💎","⭐"],"renk1":"#001020","renk2":"#001a35","vurgu":"#ffcc00","kazan_sembol":"🏆"},
    "black-lounge-bell-link":{"ad":"Black Lounge Bell Link","semboller":["🔔","7️⃣","💎","🍒","⭐","🃏","🎰","💰"],"renk1":"#0a0a0a","renk2":"#1a1a1a","vurgu":"#ffd700","kazan_sembol":"💎"},
    "40-burning-hot-bell-link":{"ad":"40 Burning Hot","semboller":["🔥","🌶️","7️⃣","💎","🍒","⭐","🎰","💰"],"renk1":"#1a0000","renk2":"#330000","vurgu":"#ff4400","kazan_sembol":"🔥"},
}

@app.route("/oyun/<slug>")
def oyun_sayfasi(slug):
    config = OYUN_CONFIGS.get(slug)
    if not config:
        return redirect(url_for("index"))
    return render_template("oyun.html", cfg=config, slug=slug, affiliate="https://2.gp/bom")


@app.errorhandler(404)
def not_found(e):
    cfg = get_settings()
    sites = Site.query.filter_by(aktif=True).order_by(Site.sira).limit(6).all()
    return render_template("404.html", cfg=cfg, sites=sites), 404

@app.errorhandler(500)
def internal_error(e):
    import traceback
    return f"<pre style='background:#111;color:#f88;padding:20px'>{traceback.format_exc()}</pre>", 500

if __name__ == "__main__":
    app.run(debug=False)
