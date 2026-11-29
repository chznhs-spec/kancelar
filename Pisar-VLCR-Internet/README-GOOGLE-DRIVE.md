# Písař – VLČR Internet (Google Drive synchronizace)

Tato verze přidává do desktopového Písaře sdílení a synchronizaci nativních `.vlcr` dokumentů přes Google Drive API. V hlavním okně je nově trvale viditelný dlaždicový panel VLČR Internet.

## Co je implementováno

- V nabídce **VLČR Internet** je pouze jedna položka: **Přihlásit se do aplikace VLČR Internet**.
- OAuth konfigurace je součástí aplikace. Uživatel nemá dialog pro výběr vlastního JSON souboru.
- Přechodová kompatibilita: pokud starší verze Písaře uložila cestu k OAuth JSON do nastavení, aplikace ji ještě automaticky načte bez dalšího dotazu. Nové instalace mají používat vloženou konfiguraci nebo interní resource soubor.
- Přihlášení každého uživatele přes oficiální Google OAuth stránku ve výchozím prohlížeči.
- Token uživatele se ukládá odděleně do profilu uživatele; není součástí dokumentu.
- Vytvoření nového `.vlcr` souboru na Google Drive a aktualizace stejného souboru podle Drive File ID.
- Výpis souborů `.vlcr` v Mém disku i dokumentů sdílených s přihlášeným uživatelem.
- Otevření sdíleného dokumentu, sdílení s dalšími uživateli jako Editor nebo Čtenář.
- Lokální automatické uložení po 1,8 s nečinnosti a následné odeslání na Drive.
- Kontrola revizí přibližně každých 3,5 sekundy, pokud je přihlášení aktivní a je otevřený cloudový dokument.
- Pokud je místní dokument čistý, novější cloudová revize se automaticky stáhne a zobrazí v editoru.
- Pokud je dokument místně rozpracovaný nebo čeká na odeslání, nová cloudová revize se automaticky otevře v samostatné kartě **Cloud** pouze pro čtení. Rozpracovaná místní verze se nepřepíše.
- Dlaždice **Použít cloudovou verzi** umožní přejít na nejnovější vzdálenou revizi. Před přijetím se aktuální místní soubor uloží jako záloha s příponou `_moje_kopie_DATUM-ČAS.vlcr`.
- Offline změny se uchovají lokálně a synchronizace se zkusí znovu po obnovení připojení.

## Důležité: synchronizace uložených verzí není živá spolupráce jako Google Dokumenty

Google Drive API ukládá a verzovaně aktualizuje soubor. Neodesílá ale jednotlivé úpravy textu ostatních uživatelů do otevřeného editoru a neumí slučovat souběžné změny vlastního binárního formátu `.vlcr`.

Tato verze proto zajišťuje téměř aktuální přehled uložených verzí (kontrola cca po 3,5 s), automatické načítání čistého dokumentu a bezpečný náhled vzdálené verze při konfliktu. Nejde o společné psaní znak po znaku, živé kurzory ani automatické slučování současných editací. Pro skutečnou spolupráci typu Google Docs bude nutná samostatná kolaborační služba a změna datového modelu editoru na synchronizované operace/CRDT nebo OT.

## Jednorázové nastavení OAuth správcem aplikace

Koncový uživatel nic nenastavuje a nevybírá žádný JSON. Správce aplikace musí jednou vložit OAuth klienta typu **Desktop app** do balíčku aplikace.

### Možnost A – konfigurace přímo v Python modulu (doporučeno pro build)

1. V Google Cloud Console vyberte projekt aplikace a ověřte, že je zapnuté Google Drive API.
2. V Google Auth Platform → Clients vytvořte OAuth Client ID typu **Desktop app**.
3. V exportovaném OAuth JSON zkopírujte hodnoty `client_id`, `project_id` a `client_secret`.
4. V souboru `pisar_google_drive.py` upravte konstantu `EMBEDDED_OAUTH_CLIENT_CONFIG`:

```python
EMBEDDED_OAUTH_CLIENT_CONFIG = {
    "installed": {
        "client_id": "VAŠE_CLIENT_ID.apps.googleusercontent.com",
        "project_id": "ID_VAŠEHO_PROJEKTU",
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
        "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
        "client_secret": "VAŠE_CLIENT_SECRET",
        "redirect_uris": ["http://localhost"]
    }
}
```

5. Znovu sestavte a distribuujte aplikaci. Uživatelé pak uvidí pouze tlačítko pro přihlášení do VLČR Internet.

### Možnost B – interní resource v aplikaci

Při sestavení aplikace lze přibalit `client_secret.json` jako resource vedle modulů aplikace. Aplikace jej automaticky načte; žádný uživatel jej nevybírá. U PyInstalleru je nutné resource zahrnout do balíčku (`--add-data`).

Desktop OAuth aplikace je veřejný klient: údaje vložené do desktopového programu nelze považovat za tajemství. Nikdy do aplikace nevkládejte uživatelské refresh/access tokeny ani serverové klíče.

## Instalace Python závislostí

V terminálu ve složce programu spusťte:

```bash
python -m pip install -r requirements-cloud.txt
```

## Používání

1. Spusťte Písaře.
2. Klikněte na dlaždici **Přihlášení VLČR Internet** nebo v menu **VLČR Internet → Přihlásit se do aplikace VLČR Internet**.
3. V prohlížeči vyberte účet Google a potvrďte oprávnění.
4. Dlaždicí **Otevřít sdílený dokument** vyberte existující `.vlcr`, nebo lokální dokument nahrajte dlaždicí **Uložit a synchronizovat**.
5. Dlaždicí **Sdílet dokument** zadejte e-mail druhého uživatele a zvolte Editor nebo Čtenář.
6. Druhý uživatel se přihlásí do stejné aplikace a otevře dokument přes **Otevřít sdílený dokument**.
7. Otevřený dokument se automaticky synchronizuje. Uložené změny druhého uživatele se obvykle zobrazí při další kontrole (nejpozději přibližně po 3,5 s plus doba stahování). Pokud má uživatel vlastní rozpracované změny, zobrazí se cloudová revize v read-only kartě Cloud.

## Google OAuth oprávnění

Implementace používá scope `https://www.googleapis.com/auth/drive`, protože Písař vyhledává dokumenty sdílené s přihlášeným uživatelem, čte a mění jejich obsah a uděluje oprávnění. Jde o široké oprávnění k souborům na Disku. Pro veřejné vydání je vhodné zvážit přechod na `drive.file` spolu s Google Pickerem. U externí OAuth aplikace ve stavu Testing mohou refresh tokeny pro Drive scopes vypršet po 7 dnech; před veřejným vydáním je třeba řešit požadavky Google na ověření aplikace.

## Testování a omezení

- `python -m py_compile pisar.py pisar_google_drive.py` ověřuje syntaxi.
- Živé OAuth přihlášení a reálnou synchronizaci je nutné ověřit na počítači s PyQt5, vloženou OAuth konfigurací a připojením k internetu.
- Kontrola revize a následné nahrání jsou samostatné Drive API požadavky; Google Drive neposkytuje atomický compare-and-swap pro tento vlastní binární obsah. Při téměř současném uploadu dvou uživatelů proto zůstává malé riziko závodu.
- Google Drive uchovává revize, ale běžné starší binární revize nemusí být zachované neomezeně dlouho. Pro dlouhodobé archivování důležitých verzí je vhodné vytvořit vlastní zálohovací strategii.
