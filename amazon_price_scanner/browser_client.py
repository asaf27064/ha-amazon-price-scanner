"""A persistent, anonymous Chromium session per Amazon marketplace - presented like an ordinary desktop browser."""
import json
import os
import platform
import re
import time
from pathlib import Path

from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.support.ui import Select, WebDriverWait

WARM_UP_AFTER = 3 * 3600      # a store not visited for this long gets its home page first, like a person would
TIMEZONE = "Asia/Jerusalem"
# Light pages: pictures, fonts and video are not downloaded (the scanner reads text only - also the product picture's
# address comes from the page's HTML). Scripts, styles and Amazon's own requests are untouched. On deal days a page
# carries hundreds of pictures and autoplay video, and three browsers at once took ~30 s a page instead of ~7.
LIGHT_PAGES = os.environ.get("LIGHT_PAGES", "true").lower() != "false"
LIGHT_BLOCKED = ["*.jpg*", "*.jpeg*", "*.png*", "*.gif*", "*.webp*", "*.avif*", "*.woff*", "*.ttf*", "*.otf*",
                 "*.mp4*", "*.webm*", "*.m3u8*", "*.m4s*", "*.mp3*"]
ISRAEL = re.compile(r"israel|israël|israele|ישראל", re.I)
LIGHT_OFF_AFTER_CHALLENGE = 24 * 3600   # a store that showed a robot check gets ordinary (full) pages for a day


class BrowserClient:
    def __init__(self, store, domain, jar, cookie_filter, data_dir):
        self.origin = f"https://www.amazon.{domain}"
        self.domain = domain
        self.cookie_filter = cookie_filter
        self.profile = Path(data_dir) / "browser" / store
        self.profile.mkdir(parents=True, exist_ok=True)
        options = webdriver.ChromeOptions()
        options.binary_location = os.environ.get("CHROMIUM_BINARY", "/usr/bin/chromium-browser")
        options.add_argument("--headless=new")
        options.add_argument(f"--user-data-dir={self.profile}")
        options.add_argument("--window-size=1365,900")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--no-first-run")
        locale = {"it": "it-IT", "fr": "fr-FR", "es": "es-ES", "de": "de-DE",
                  "uk": "en-GB", "us": "en-US"}[store]
        options.add_argument(f"--lang={locale}")
        options.add_experimental_option("prefs", {"intl.accept_languages": locale})
        # Chromium's namespace sandbox cannot nest inside HA's restricted container.
        # Run as the dedicated scanner user within the add-on's container isolation.
        options.add_argument("--no-sandbox")
        # An ordinary browser: no "controlled by automated software" switch, no navigator.webdriver flag.
        options.add_argument("--disable-blink-features=AutomationControlled")
        options.add_experimental_option("excludeSwitches", ["enable-automation"])
        options.add_experimental_option("useAutomationExtension", False)
        # Keep Chromium's real TLS stack, JavaScript and cookie handling.
        options.page_load_strategy = "eager"
        self.locale = locale
        self.driver = webdriver.Chrome(
            service=Service(os.environ.get("CHROMEDRIVER", "/usr/bin/chromedriver")), options=options)
        self.driver.set_page_load_timeout(45)
        self.light = False
        try:
            self._look_ordinary()
            if LIGHT_PAGES and time.time() >= self._light_off_until():
                self._set_light(True)
            self._restore_session_cookies()
            existing = self.driver.execute_cdp_cmd("Network.getCookies", {"urls": [self.origin]})
            has_session = any(c["name"] == "session-id" for c in existing.get("cookies", []))
            # Worker cookies seed a NEW profile only. Its light fallback can change
            # the shared jar; that must not overwrite this browser's live session.
            if not has_session:
                self._seed(jar)
        except Exception:
            self.close()
            raise

    def _seed(self, jar):
        for part in jar.split(";"):
            if "=" not in part:
                continue
            name, value = part.strip().split("=", 1)
            if self.cookie_filter.fullmatch(name):
                self.driver.execute_cdp_cmd("Network.setCookie", {
                    "name": name, "value": value, "domain": f".amazon.{self.domain}",
                    "path": "/", "secure": True})

    def reset_session(self, jar):
        """Amazon dropped this profile's delivery location (its pages say another country, e.g. 24.11.2026: the UK
        profile showed "Netherlands", the French one "États-Unis" - every page of those stores failed for a day).
        Drop the profile's Amazon session and start again from the tracker's cookies (an Israel session)."""
        self.driver.execute_cdp_cmd("Network.clearBrowserCookies", {})
        try:
            (self.profile / "session-cookies.json").unlink()
        except FileNotFoundError:
            pass
        self._seed(jar)

    def choose_israel(self):
        """The open page delivers elsewhere: open "Deliver to" and pick Israel in its country list, as a person does.
        Amazon applies the country and reloads the page by itself (amazon.fr, 4.12.2026); a layout that asks to confirm
        gets its button pressed. True when the header then says Israel."""
        d = self.driver
        here = lambda: d.execute_script(
            "var e=document.querySelector('#glow-ingress-line2');return e?e.textContent:''") or ""
        try:
            opener = [e for e in d.find_elements("css selector", "#nav-global-location-popover-link, #glow-ingress-block")
                      if e.is_displayed()]
            if not opener:
                print("browser: no 'Deliver to' button on the page", flush=True)
                return False
            opener[0].click()
            box = WebDriverWait(d, 15).until(lambda d: [e for e in d.find_elements("css selector", "#GLUXCountryList")
                                                        if e.is_displayed()])[0]
            try:
                Select(box).select_by_value("IL")
            except Exception:              # a drawn (not native) list: the same choice through the page's own select
                d.execute_script("arguments[0].value='IL';arguments[0].dispatchEvent(new Event('change',{bubbles:true}))", box)
            time.sleep(1.5)
            for e in d.find_elements("css selector", '[name="glowDoneButton"], .a-popover-footer .a-button-primary input'):
                try:
                    if e.is_displayed():
                        e.click()
                        break
                except Exception:
                    break                  # the page already reloaded
            WebDriverWait(d, 20, ignored_exceptions=(Exception,)).until(
                lambda d: ISRAEL.search(here()) and d.execute_script("return document.readyState") == "complete")
            self._note_visit()
            return True
        except Exception as e:
            print("browser: could not choose Israel:", type(e).__name__, flush=True)
            return False

    def _look_ordinary(self):
        """The same Chromium, without the headless label and with the household's time zone."""
        try:
            ua = self.driver.execute_script("return navigator.userAgent") or ""
            if "HeadlessChrome" in ua:
                m = re.search(r"HeadlessChrome/((\d+)[\d.]*)", ua)
                major, full = (m.group(2), m.group(1)) if m else ("120", "120.0.0.0")
                machine = platform.machine().lower()      # the add-on runs on amd64, aarch64 and armv7 hosts
                arch = "arm" if machine.startswith(("aarch64", "arm")) else "x86"
                bits = "64" if ("64" in machine) else "32"
                # the client-hint headers must agree with the user agent (Sec-CH-UA and friends)
                self.driver.execute_cdp_cmd("Network.setUserAgentOverride", {
                    "userAgent": ua.replace("HeadlessChrome", "Chrome"),
                    "acceptLanguage": f"{self.locale},{self.locale[:2]};q=0.9,en;q=0.8",
                    "userAgentMetadata": {"brands": [{"brand": "Chromium", "version": major}, {"brand": "Not_A Brand", "version": "24"}],
                                          "fullVersionList": [{"brand": "Chromium", "version": full}, {"brand": "Not_A Brand", "version": "24.0.0.0"}],
                                          "fullVersion": full, "platform": "Linux", "platformVersion": "", "architecture": arch,
                                          "model": "", "mobile": False, "bitness": bits, "wow64": False}})
            self.driver.execute_cdp_cmd("Emulation.setTimezoneOverride", {"timezoneId": TIMEZONE})
        except Exception as e:
            print("browser: could not adjust the presentation:", type(e).__name__, flush=True)

    def _light_off_until(self):
        try:
            return float((self.profile / "light-off-until").read_text())
        except (FileNotFoundError, ValueError):
            return 0.0

    def _set_light(self, on):
        try:
            self.driver.execute_cdp_cmd("Network.enable", {})
            self.driver.execute_cdp_cmd("Network.setBlockedURLs", {"urls": LIGHT_BLOCKED if on else []})
            self.light = on
        except Exception as e:
            print("browser: light pages not available:", type(e).__name__, flush=True)
            self.light = False

    def full_pages(self):
        """A robot check appeared: this store loads ordinary, complete pages from now on (and for a day)."""
        if not self.light:
            return
        try:
            (self.profile / "light-off-until").write_text(str(time.time() + LIGHT_OFF_AFTER_CHALLENGE))
        except OSError:
            pass
        self._set_light(False)

    def _last_visit(self):
        try:
            return float((self.profile / "last-visit").read_text())
        except (FileNotFoundError, ValueError):
            return 0.0

    def _note_visit(self):
        try:
            (self.profile / "last-visit").write_text(str(time.time()))
        except OSError:
            pass

    def _wait_loaded(self):
        try:
            WebDriverWait(self.driver, 15).until(
                lambda d: d.execute_script("return document.readyState") == "complete")
        except TimeoutException:
            pass

    def needs_warm_up(self):
        """A store not visited for a while: a person would open the store first, not a product page."""
        return time.time() - self._last_visit() > WARM_UP_AFTER

    def warm_up(self, parse):
        """The store's home page - one paced, counted page like any other; the caller checks it for a challenge."""
        try:
            self.driver.get(self.origin + "/")
        except TimeoutException:
            self.driver.execute_script("window.stop()")
            return {"status": "error: browser navigation timeout"}
        self._wait_loaded()
        self._note_visit()
        raw = parse(self.driver.page_source)
        raw["transport"] = "browser"
        if raw.get("captcha"):
            self.full_pages()
        return raw

    def _navigate(self, url):
        """Open a page the way a person gets there: from the current store page when one is open (so it carries a
        referrer); a fresh browser opens it directly, like a bookmark."""
        on_site = False
        try:
            on_site = str(self.driver.current_url or "").startswith(self.origin)
        except Exception:
            pass
        if on_site:
            try:
                self.driver.execute_script("window.__leaving=1;location.assign(arguments[0])", url)
                WebDriverWait(self.driver, 45).until(lambda d: not d.execute_script("return window.__leaving"))
                self._note_visit()
                return
            except TimeoutException:
                self.driver.execute_script("window.stop()")
                raise
            except Exception:
                pass                                   # fall back to a plain navigation
        self.driver.get(url)
        self._note_visit()

    def _restore_session_cookies(self):
        """Chromium saves persistent cookies itself; retain session cookies on restart too."""
        try:
            saved = json.loads((self.profile / "session-cookies.json").read_text())
        except (FileNotFoundError, ValueError):
            return
        current = self.driver.execute_cdp_cmd("Network.getCookies", {"urls": [self.origin]})["cookies"]
        keys = {(c["name"], c["domain"], c["path"]) for c in current}
        for cookie in saved:
            if (cookie["name"], cookie["domain"], cookie["path"]) not in keys:
                self.driver.execute_cdp_cmd("Network.setCookie", cookie)

    def _save_session_cookies(self):
        cookies = self.driver.execute_cdp_cmd("Network.getCookies", {"urls": [self.origin]})["cookies"]
        fields = ("name", "value", "domain", "path", "secure", "httpOnly", "sameSite")
        session = [{k: c[k] for k in fields if k in c} for c in cookies if c.get("session")]
        temp = self.profile / "session-cookies.tmp"
        temp.write_text(json.dumps(session))
        temp.replace(self.profile / "session-cookies.json")

    def fetch(self, asin, parse, original_jar, query=""):
        url = f"{self.origin}/dp/{asin}{query}"
        try:
            self._navigate(url)
        except TimeoutException:
            # A timed out navigation may still show the previous product. Never use it.
            self.driver.execute_script("window.stop()")
            return {"status": "error: browser navigation timeout"}, original_jar
        try:
            WebDriverWait(self.driver, 15).until(lambda d: d.find_elements(
                "css selector", '#productTitle, form[action*="validateCaptcha"], #captchacharacters'))
        except TimeoutException:
            pass
        # Delivery fragments can arrive after the product title at DOMContentLoaded: wait for the delivery block
        # itself (or the "unavailable" box), not for the whole page - on deal days the page keeps loading widgets
        # for a long time after the price and delivery are there (6.10: 28 s a page instead of 7, scans of 80 minutes)
        try:
            WebDriverWait(self.driver, 10).until(lambda d: d.find_elements(
                "css selector", '#mir-layout-DELIVERY_BLOCK, #deliveryBlockMessage, #availability, #outOfStock, #usedBuySection')
                or d.execute_script("return document.readyState") == "complete")
        except TimeoutException:
            pass
        raw = parse(self.driver.page_source)
        raw["transport"] = "browser"
        if raw.get("captcha") or not raw.get("title"):
            if raw.get("captcha"):
                self.full_pages()
            if not raw.get("captcha"):
                raw["status"] = "error: product page missing"
                raw["pageMessage"] = self.driver.find_element("tag name", "body").text[:500]
            return raw, original_jar
        cookies = self.driver.get_cookies()
        jar = "; ".join(f"{c['name']}={c['value']}" for c in cookies
                        if self.cookie_filter.fullmatch(c["name"]))
        return raw, jar

    def get_html(self, url):
        """Any Amazon page (e.g. search results) after it finished loading."""
        try:
            self._navigate(url)
        except TimeoutException:
            self.driver.execute_script("window.stop()")
            return None                                   # not loaded - the caller treats it as a failure
        try:
            WebDriverWait(self.driver, 15).until(
                lambda d: d.execute_script("return document.readyState") == "complete")
        except TimeoutException:
            pass
        return self.driver.page_source

    def close(self):
        driver = getattr(self, "driver", None)
        if driver:
            try:
                self._save_session_cookies()
            except Exception:
                pass  # preserve the previous snapshot if the driver has already crashed
            self.driver = None
            try:
                driver.quit()
            except Exception:
                pass  # a crashed Chromium must not replace the scan result
