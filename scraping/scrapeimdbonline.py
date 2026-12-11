import requests, re, time, random, math, atexit
from bs4 import BeautifulSoup
import os.path
from seleniumbase import Driver
from selenium.common.exceptions import WebDriverException
from model.media import Media
from model.mediaconnection import MediaConnection
from model.person import Person
from model.credit import Credit
from model.imdbinterestid import parseInterestID, formatInterestID
from model.exceptions import ScrapingError
from model.verbosity import printAlways, printDetail
from PIL import Image

# every ScrapeIMDbOnline instance registers itself here (see __init__) so _closeAllBrowsers can
# sweep up any still-open Chrome/chromedriver process at interpreter shutdown -- the only reliable
# backstop against a KeyboardInterrupt (or any other unhandled exception) skipping past a
# call site's normal cleanup. atexit callbacks are guaranteed to run during Python's shutdown
# sequence -- including after an unhandled exception has finished propagating to the top -- and,
# crucially, while modules like logging are still fully intact, unlike a bare __del__ fired late by
# the garbage collector (the likely cause of the "Exception ignored in __del__" / TypeError-from-
# already-torn-down-logging failures observed from undetected-chromedriver's own quit() elsewhere
# in this codebase).
_activeBrowsers = []

def _closeAllBrowsers():
    for instance in list(_activeBrowsers):
        instance.close()

atexit.register(_closeAllBrowsers)

class ScrapeIMDbOnline:

    headers = {"Accept-Language": "en-US,en;q=0.5", 'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; WOW64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/100.0.4896.75 Safari/537.36'}

    TARGET_WIDTH = 380
    TARGET_HEIGHT = 562

    # maps the type label IMDb shows in <title> (e.g. "Roundhay Garden Scene (Short 1888) - IMDb")
    # to our internal titleType strings; a plain movie shows no label at all
    titleTypeLabels = {
        "": "movie",
        "Short": "short",
        "Video": "video",
        "TV Movie": "tvMovie",
        "TV Special": "tvSpecial",
        "TV Short": "tvShort",
        "TV Episode": "tvEpisode",
    }

    def __init__(self, cover_directory, thumbnail_directory, delay = 0, maxCount = 0, profile_dir = None, headless = False, page_load_wait = 4,
                 page_load_timeout = 60, network_retry_max_wait = 600, network_retry_delay = 30):
        self.cover_directory = cover_directory
        self.thumbnail_directory = thumbnail_directory
        self.delay = delay
        self.maxCount = maxCount
        self.profile_dir = profile_dir
        self.headless = headless
        self.page_load_wait = page_load_wait # seconds to wait after each __navigate for the page to render before scraping its DOM
        self.page_load_timeout = page_load_timeout # seconds a single page-navigation attempt may take before it counts as failed (see _retryOnNetworkError)
        self.network_retry_max_wait = network_retry_max_wait # total seconds to keep retrying a navigation/download after a connectivity failure, see _retryOnNetworkError
        self.network_retry_delay = network_retry_delay # seconds between retries, see _retryOnNetworkError
        self.__interestNameMap = None # lazily-fetched cache, see __getGlobalInterestNameMap
        # integer interest id -> the slug of its page address ("epic-adventure"): IMDb's links to interests no longer carry the
        # id (/interest/epic-adventure/, not /interest/in0000015/), so an interest's page is reached through its slug, which is
        # learned wherever the ids are (a title page's interest list, the interest directory) -- see __scrapeAllInterests
        self.__interestSlugs = {}

        # the browser itself is started lazily, on first __navigate call -- a sync run that never
        # needs to scrape anything online (nothing newly added) never has to launch Chrome at all
        self.browser = None

        _activeBrowsers.append(self) # see _closeAllBrowsers' docstring-equivalent comment above

    def __launchBrowser(self, headless):
        # user_data_dir reuses cookies/session state across runs (created automatically by Chrome
        # if missing, safe to pass through even when self.profile_dir is None -- that's
        # user_data_dir's own default too), so IMDb sees a returning browser rather than a
        # brand-new one every time
        browser = Driver(uc=True, headless=headless, locale_code="en-US", user_data_dir=self.profile_dir, window_size="1920,1080")
        browser.maximize_window()
        browser.implicitly_wait(10)
        browser.set_page_load_timeout(self.page_load_timeout) # otherwise defaults to 300s -- see _retryOnNetworkError
        time.sleep(5)
        return browser

    def _retryOnNetworkError(self, description, retryableExceptions, fn):
        """Retries fn() (a zero-argument callable) for up to self.network_retry_max_wait seconds in
        total -- wall-clock, across every attempt and delay combined, not per attempt -- while it
        keeps raising one of retryableExceptions, waiting self.network_retry_delay seconds (or
        whatever's left of the budget, if less) between attempts. For transient connectivity
        problems only -- a dropped/refused/reset connection, DNS briefly failing, a stalled request
        -- never for anything that means the request genuinely won't succeed no matter how many
        times it's retried (an IMDb block, a human-verification page, a 404, an unexpected page
        structure); callers keep handling those separately, outside fn(), same as before this
        existed. Shared by __navigate (a browser.get call) and ScrapeIMDbOffline's dataset downloads
        (requests.get calls, via this instance), so both survive the same kind of outage the same
        way. Raises ScrapingError, wrapping the last exception, once the budget is used up."""
        deadline = time.monotonic() + self.network_retry_max_wait
        while True:
            try:
                return fn()
            except retryableExceptions as e:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ScrapingError(description + " failed after retrying for " + str(self.network_retry_max_wait) +
                                         "s (last error: " + str(e).splitlines()[0] + ")") from e
                delay = min(self.network_retry_delay, remaining)
                printAlways("WARNING: " + description + " failed (" + str(e).splitlines()[0] + "). Trying again in " +
                            str(round(delay)) + "s, giving up after " + str(self.network_retry_max_wait) + "s in total.")
                time.sleep(delay)

    def __isHumanVerificationPage(self):
        # IMDb's bot-detection challenge is a standard AWS WAF CAPTCHA page: <title>Human
        # Verification</title> plus a #captcha-container div the awswaf.com scripts render into.
        # Both are checked (rather than the title alone) since it's the more specific, harder to
        # coincidentally collide with signal -- see a real captured occurrence for tt31195136.
        if self.browser.title != "Human Verification":
            return False
        return len(self.browser.find_elements("id", "captcha-container")) > 0

    def __isBlockedResponse(self):
        # a bare, minimal HTTP-error shell page (title and body both just e.g. "403 Forbidden"),
        # served at the edge/CDN before ever reaching IMDb's own application -- unlike
        # __isHumanVerificationPage's AWS WAF CAPTCHA, there's no interactive challenge here to
        # detect and route to __handleHumanVerification; it's an outright refusal. Confirmed via a
        # real captured occurrence: headless Chrome navigating to a title page got back exactly a
        # bare 403 with no further content, no CAPTCHA offered at all -- almost certainly IMDb (or
        # its CDN) blocking headless Chrome specifically. Matched by shape (title == "<code>
        # <reason>") rather than hardcoding "403", so a differently-coded block (e.g. 429 Too Many
        # Requests, 503 Service Unavailable) is caught the same way -- no real IMDb page title is
        # ever shaped like this.
        return bool(re.fullmatch(r"\d{3} [A-Za-z ]+", self.browser.title))

    def __quitBrowser(self):
        """Best-effort self.browser.quit() -- never lets a failure here propagate, since
        undetected-chromedriver's own quit() has been observed to raise on its own (e.g. against
        already-torn-down interpreter state late in shutdown). Shared by close() and
        __handleHumanVerification's mid-flow browser restarts, so a quit() failure can't abort
        either -- one browser failing to close cleanly shouldn't stop a restart (or the cleanup of
        any other still-open instance) from proceeding."""
        try:
            self.browser.quit()
        except Exception as e:
            printAlways("WARNING: failed to cleanly close the browser: " + str(e))

    def __handleHumanVerification(self, url):
        printAlways("Human verification required -- reopening the browser so you can solve it...")
        self.__quitBrowser()
        self.browser = self.__launchBrowser(False)
        self.browser.get(url)
        input("Solve the verification in the browser window, then press Enter here to continue...")
        if self.__isHumanVerificationPage():
            raise ScrapingError("human verification still present after manual solve attempt")
        self.__quitBrowser()
        self.browser = self.__launchBrowser(self.headless)
        self.browser.get(url)
        time.sleep(self.page_load_wait)
        if self.__isHumanVerificationPage():
            raise ScrapingError("human verification still present after browser restart")

    def __navigate(self, url):
        if self.browser is None:
            self.browser = self.__launchBrowser(self.headless)
        # WebDriverException covers both a hung attempt hitting page_load_timeout (TimeoutException
        # is a subclass) and an outright connectivity failure (refused/reset, DNS) -- everything a
        # plain browser.get() can raise on its own, before the page has even loaded, as opposed to
        # the structural/content checks below (never retried, see _retryOnNetworkError)
        self._retryOnNetworkError("navigating to " + url, (WebDriverException,), lambda: self.browser.get(url))
        time.sleep(self.page_load_wait)
        if self.__isBlockedResponse():
            raise ScrapingError("IMDb returned a bare '" + self.browser.title + "' response for " + url +
                                 " -- no interactive challenge was offered, so this can't be solved the way " +
                                 "human verification can. " +
                                 ("This is likely IMDb blocking headless Chrome outright; try headless=false in config.ini."
                                  if self.headless else "Cause unclear -- this wasn't expected outside headless mode."))
        if self.__isHumanVerificationPage():
            self.__handleHumanVerification(url)

    def close(self):
        """Closes the browser, if one was ever launched -- the one real cleanup path, safe to call
        more than once (via an explicit call, __del__, and/or _closeAllBrowsers' atexit sweep, in
        whatever order they happen to fire). Never lets a failure here propagate or block cleanup
        of any other still-open instance: undetected-chromedriver's own quit() has been observed to
        raise on its own (e.g. against already-torn-down interpreter state late in shutdown), and
        one browser failing to close cleanly shouldn't stop the rest from being tried."""
        if self.browser is not None:
            self.__quitBrowser()
            self.browser = None
        if self in _activeBrowsers:
            _activeBrowsers.remove(self)

    def __del__(self):
        self.close()

    def __printStepHeader(self, number, description):
        """Prints a step-header line matching main.py's syncLocal step numbering, for the steps
        (7, 8, 9, 12, 15) that are owned by a single method here rather than inline in main.py. Only
        ever called once a method has already confirmed it has something to do -- see each
        caller's own emptiness/todo check. Always printed, regardless of config.VERBOSITY -- see
        verbosity.printAlways."""
        printAlways("\nStep " + str(number) + ": " + description)

    def __printProgress(self, index, total, media):
        """Prints a uniform per-title progress line for an online-scraping loop -- used by every
        method here that visits one IMDb page per title (downloadCovers, scrapeMainPages,
        parseMediaConnections, scrapeFullCredits, fillMissingBasics), so the same title/id/count
        format shows up regardless of which of those is currently running. Printed at
        config.VERBOSITY >= LEVEL_NORMAL -- see verbosity.printDetail."""
        printDetail("  [" + str(index) + "/" + str(total) + "] " + str(media.original_title) + " (" + media.getIDString() + ")")

    def restrictToScrapeBudget(self, mediaDict):
        """Restricts mediaDict to at most self.maxCount 'units' before any online scraping starts,
        so a sync run can never be cut off midway through a series: an episode always counts
        together with its parent series (identified via series_imdb_id) as a single unit, rather
        than each episode counting individually. maxCount == 0 means unlimited (the existing
        convention for the config value), in which case mediaDict is returned unchanged. Order of
        first appearance is preserved. Once a unit's budget slot is taken, every entry belonging to
        it is kept regardless of how many episodes that turns out to be -- the cap bounds the number
        of titles considered per run, not the number of online page visits."""
        if not self.maxCount:
            return mediaDict

        selectedUnits = set()
        result = {}
        for imdb_id, medium in mediaDict.items():
            unitKey = medium.series_imdb_id if medium.series_imdb_id is not None else imdb_id
            if unitKey not in selectedUnits:
                if len(selectedUnits) == self.maxCount:
                    continue
                selectedUnits.add(unitKey)
            result[imdb_id] = medium
        return result

    def downloadCovers(self, mediaDict):
        """Downloads a cover for every medium in mediaDict that doesn't already have one on disk.
        Silent (no step header, no output at all) if every medium already has a cover file --
        matches every other step's "only announce it if there's actually something to do" rule."""

        todo = [m for m in mediaDict.values() if not os.path.isfile(os.path.join(self.cover_directory, m.getIDString() + ".jpg"))]
        if len(todo) == 0:
            return

        self.__printStepHeader(15, "recovering missing covers")

        count = 0
        first = True

        for i, currentMedia in enumerate(todo, 1):
            if first:
                first = False
            else:
                self.__sleep()

            self.__printProgress(i, len(todo), currentMedia)

            coverPath = os.path.join(self.cover_directory, currentMedia.getIDString() + ".jpg")
            self.__navigate("https://www.imdb.com/title/" + currentMedia.getIDString() + "/")

            self.__downloadCoverFromLoadedMainPage(currentMedia, coverPath)

            count += 1
            if count == self.maxCount:
                return

    def scrapeMainPages(self, mediaDict, knownInterestIDs, isoLanguageLookup, isoCountryLookup, knownIgnoredIDs):
        """For every medium in mediaDict, visits its IMDb main page (and possibly, briefly, one or
        more /interest/<slug>/ pages while classifying newly-discovered chips) and:
        - always scrapes its interests (standard genres and subgenres alike), its languages and
          countries of origin (from the page's Details section, in IMDb's order -- the first
          language is the primary language) and its plot summary. The interest chip row on the page
          holds at most 10 chips, subgenres first and genres last, so a title with many subgenres
          loses its last subgenres and some or all of its genres there; the complete list is
          therefore read from the page's embedded data instead (see __scrapeAllInterests)
        - downloads its cover if the file doesn't already exist, but ONLY if it's not a series and
          its primary language exists and is English (covers for series, for titles with any other
          primary language and for titles with no language listed at all are always added manually,
          never auto-downloaded -- see main.py's downloadCovers call for the matching restriction on
          the cover-backfill path)

        knownInterestIDs is a set of already-known IMDb interest ids, mutated in place as new ones
        are discovered. isoLanguageLookup/isoCountryLookup are the {raw_code: canonical code} maps
        from DBControl.getIsoLanguageLookup/getIsoCountryLookup -- unlike knownInterestIDs, both are
        fixed, complete reference tables, so they're read-only here, never mutated (see
        __resolveLanguageCodes/__resolveCountryCodes). knownIgnoredIDs is a set of already-seen
        franchise-, language- or studio-type interest ids (ignored entirely, see __classifyChips), also
        mutated in place. Returns (newInterestRegistrations, newIgnoredRegistrations):
        newInterestRegistrations is a list of (imdb_interest_id, name, description,
        parent_imdb_interest_id) tuples in dependency order (a subgenre's parent always appears
        before the subgenre itself); newIgnoredRegistrations is a list of (imdb_interest_id, name,
        type) tuples. Persist via DBControl (see main.py's step 13) in the order returned."""

        if len(mediaDict) == 0:
            return [], []

        self.__printStepHeader(7, "scraping main pages (interests, languages, countries, covers)")

        newInterestRegistrations = []
        newIgnoredRegistrations = []
        first = True

        for i, currentMedia in enumerate(mediaDict.values(), 1):
            if first:
                first = False
            else:
                self.__sleep()

            self.__printProgress(i, len(mediaDict), currentMedia)

            self.__navigate("https://www.imdb.com/title/" + currentMedia.getIDString() + "/")

            # everything read straight off the loaded page comes first, before classifying chips
            # below possibly navigates away to separate /interest/... pages
            interests = self.__scrapeAllInterests(currentMedia.getIDString())
            currentMedia.plot_summary = self.__scrapePlotSummary()
            languages, countries = self.__scrapeLanguagesAndCountries(currentMedia.getIDString())
            self.__warnIfNoLanguageOrCountry(currentMedia, languages, countries)
            currentMedia.languages = self.__resolveLanguageCodes(languages, isoLanguageLookup)
            currentMedia.countries = self.__resolveCountryCodes(countries, isoCountryLookup)

            attachedInterestIDs, newInterestRegs, newIgnoredRegs, navigatedAway = self.__classifyChips(interests, knownInterestIDs, knownIgnoredIDs, currentMedia.getIDString())
            currentMedia.interests = attachedInterestIDs
            newInterestRegistrations.extend(newInterestRegs)
            newIgnoredRegistrations.extend(newIgnoredRegs)

            # cover download needs the browser back on the title's own main page -- classifying
            # newly-discovered interests above may have navigated away to separate /interest/...
            # pages, so only re-navigate (an extra page load) when that actually happened. Series
            # are excluded -- IMDb only offers the latest season's cover as a series' "main" image,
            # which isn't what should represent the whole series locally. Movies whose primary
            # language isn't English, or that list no language at all, get the same manual-only
            # treatment as series (by explicit choice, not auto-downloaded); in both cases a cover
            # is instead added manually (see main.py's downloadCovers call for the matching
            # restriction on the cover-backfill path). titleType is still the local-scrape
            # placeholder here ("localSeries"), since offline parsing hasn't resolved it to a real
            # IMDb type yet.
            if currentMedia.titleType not in ["localSeries"] + Media.seriesTitleTypes and currentMedia.languages[:1] == ["eng"]:
                coverPath = os.path.join(self.cover_directory, currentMedia.getIDString() + ".jpg")
                if not os.path.isfile(coverPath):
                    if navigatedAway:
                        self.__navigate("https://www.imdb.com/title/" + currentMedia.getIDString() + "/")
                    self.__downloadCoverFromLoadedMainPage(currentMedia, coverPath)

        return newInterestRegistrations, newIgnoredRegistrations

    def scrapeInterestsLanguagesAndCountries(self, mediaDict, knownInterestIDs, knownIgnoredIDs, isoLanguageLookup, isoCountryLookup):
        """Re-reads everything scrapeMainPages stores except the cover -- interests, languages,
        countries of origin and the plot summary -- of every medium in mediaDict from its IMDb main
        page, exactly as scrapeMainPages would for a title it had never seen, for refreshing titles scraped
        earlier (see tools/rescrape_interests_countries.py). Arguments are as for scrapeMainPages
        (knownInterestIDs/knownIgnoredIDs are mutated in place; isoLanguageLookup/isoCountryLookup
        are DBControl.getIsoLanguageLookup()/getIsoCountryLookup()). Returns ({imdb_id: (interest
        ids, resolved language codes, resolved country codes, plot summary or None)},
        newInterestRegistrations, newIgnoredRegistrations) -- the registrations to be
        persisted by the caller in the order returned, as for scrapeMainPages. The result is the
        title's complete current state, for the caller to REPLACE what's stored with, not to add to."""
        if len(mediaDict) == 0:
            return {}, [], []

        results = {}
        newInterestRegistrations = []
        newIgnoredRegistrations = []
        first = True

        for i, currentMedia in enumerate(mediaDict.values(), 1):
            if first:
                first = False
            else:
                self.__sleep()

            self.__printProgress(i, len(mediaDict), currentMedia)
            self.__navigate("https://www.imdb.com/title/" + currentMedia.getIDString() + "/")

            # same order as scrapeMainPages: everything read straight off the loaded page before
            # classifying chips can navigate away from it
            interests = self.__scrapeAllInterests(currentMedia.getIDString())
            plotSummary = self.__scrapePlotSummary()
            languages, countries = self.__scrapeLanguagesAndCountries(currentMedia.getIDString())
            self.__warnIfNoLanguageOrCountry(currentMedia, languages, countries)
            languageCodes = self.__resolveLanguageCodes(languages, isoLanguageLookup)
            countryCodes = self.__resolveCountryCodes(countries, isoCountryLookup)

            attachedInterestIDs, newInterestRegs, newIgnoredRegs, _ = self.__classifyChips(interests, knownInterestIDs, knownIgnoredIDs, currentMedia.getIDString())
            results[currentMedia.imdb_id] = (attachedInterestIDs, languageCodes, countryCodes, plotSummary)
            newInterestRegistrations.extend(newInterestRegs)
            newIgnoredRegistrations.extend(newIgnoredRegs)

        return results, newInterestRegistrations, newIgnoredRegistrations

    def fillMissingBasics(self, mediaDict):
        """For locally-owned titles missing from the offline IMDb datasets (flagged via
        needsOnlineFallback -- movies/series, or now episodes too), scrapes titleType,
        primary_title, original_title, start_year (cross-checked against the already-known local
        value), end_year, rating and vote count from the title's main page. The locally-parsed
        folder name is not trusted as a source for original_title; it's scraped from the page's
        separate "Original title:" line when shown, or set equal to primary_title when it isn't
        (i.e. they're the same). Vote counts abbreviated by IMDb (e.g. "7.7K") are accepted as an
        approximation (printed to stdout when this happens) rather than an exact figure, since
        that's all that's available once a title crosses IMDb's abbreviation threshold.

        start_year normally comes from a releaseinfo link; for an episode specifically, a plain
        "Episode aired <date>" list item is tried as a fallback when that link isn't there (seen on
        older/anthology-series episodes), and start_year is the one field allowed to come back
        empty when even that isn't present either -- a real, if fairly common, IMDb gap for very
        obscure episodes (their own page shows no release year anywhere at all) -- left as None
        rather than raised on, so the caller can approximate it from the offline dataset instead
        (see ScrapeIMDbOffline.approximateEpisodeStartYear, used by main.py step 12). A movie/series
        missing its year entirely is still unexpected and still raises, same as every other field
        for every title type. Raises on anything else unexpected."""

        if len(mediaDict) == 0:
            return

        self.__printStepHeader(12, "online fallback for titles missing from the offline dataset")

        first = True
        for i, currentMedia in enumerate(mediaDict.values(), 1):
            if first:
                first = False
            else:
                self.__sleep()

            self.__printProgress(i, len(mediaDict), currentMedia)

            self.__navigate("https://www.imdb.com/title/" + currentMedia.getIDString() + "/")

            # title type, from the document title's "(<type>[ <year>]) - IMDb" suffix -- the year is
            # extracted separately below rather than folded into this same match, since it's not
            # always present (see the release-year block further down)
            localTitleType = currentMedia.titleType # "localMovie"/"localSeries" (set during local scraping), or None for an episode -- episodes never get a local-scrape placeholder, see Media.__init__

            docTitle = self.browser.execute_script("return document.title;")
            match = re.search(r"\(([^()]*)\)\s*-\s*IMDb$", docTitle or "")
            if not match:
                raise ScrapingError("could not parse title type from document title: " + str(docTitle))
            parenContent = match.group(1).strip()
            yearInTitleMatch = re.search(r"(\d{4})(?:–\d{4})?$", parenContent)
            typeLabel = (parenContent[:yearInTitleMatch.start()] if yearInTitleMatch else parenContent).strip()
            if typeLabel not in self.titleTypeLabels:
                raise ScrapingError("unknown title type label '" + typeLabel + "' for " + currentMedia.getIDString())
            scrapedTitleType = self.titleTypeLabels[typeLabel]

            if ((localTitleType == "localMovie" and scrapedTitleType not in Media.movieTitleTypes)
                or (localTitleType == "localSeries" and scrapedTitleType not in Media.seriesTitleTypes)
                or (currentMedia.series_imdb_id is not None and scrapedTitleType not in Media.episodeTitleTypes)):
                raise ScrapingError("title type " + scrapedTitleType + " not acceptable for local parsing result " + str(localTitleType))

            currentMedia.titleType = scrapedTitleType

            # primary title
            primary_title = self.browser.execute_script("""
                const el = document.querySelector('[data-testid="hero__pageTitle"]');
                return el ? el.innerText.trim() : null;
            """)
            if not primary_title:
                raise ScrapingError("could not find primary title for " + currentMedia.getIDString())
            currentMedia.primary_title = primary_title

            # original title: only shown separately from the primary title when they differ
            # (e.g. https://www.imdb.com/title/tt36459128/); falls back to the primary title
            # otherwise. The locally-parsed folder name is not used as a source here.
            origTitleMatches = self.browser.execute_script("""
                const hero = document.querySelector('[data-testid="hero-parent"]');
                if (!hero) return null;
                return Array.from(hero.querySelectorAll('div'))
                    .filter(el => el.children.length === 0 && el.textContent.trim().startsWith('Original title:'))
                    .map(el => el.innerText.trim());
            """)
            if origTitleMatches is None:
                raise ScrapingError("hero section not found for " + currentMedia.getIDString())
            if len(origTitleMatches) > 1:
                raise ScrapingError("multiple 'Original title:' elements found for " + currentMedia.getIDString())
            if len(origTitleMatches) == 1:
                original_title = origTitleMatches[0][len("Original title:"):].strip()
                if not original_title:
                    raise ScrapingError("empty original title for " + currentMedia.getIDString())
                currentMedia.original_title = original_title
            else:
                currentMedia.original_title = primary_title

            # release year, cross-checked against the already-known (locally-parsed) year. Two
            # different layouts have been seen for an episode's year when there's no releaseinfo
            # link: a plain "Episode aired <date>" list item (tried as a fallback below -- seen on
            # older/anthology-series episodes), or nothing at all (left as None for the caller to
            # approximate instead, see ScrapeIMDbOffline.approximateEpisodeStartYear). Either
            # fallback is tolerated only for an episode -- a movie/series missing it entirely is
            # still unexpected and still raises.
            yearLinks = self.browser.execute_script("""
                const hero = document.querySelector('[data-testid="hero-parent"]');
                if (!hero) return null;
                return Array.from(hero.querySelectorAll('a[href*="/releaseinfo"]')).map(a => a.innerText.trim());
            """)
            if yearLinks is None or len(yearLinks) > 1 or (len(yearLinks) == 1 and not re.fullmatch(r"\d{4}", yearLinks[0])):
                raise ScrapingError("could not uniquely determine release year for " + currentMedia.getIDString() + ": " + str(yearLinks))

            scrapedYear = None
            if len(yearLinks) == 1:
                scrapedYear = int(yearLinks[0])
            elif scrapedTitleType in Media.episodeTitleTypes:
                episodeAiredLines = self.browser.execute_script("""
                    const hero = document.querySelector('[data-testid="hero-parent"]');
                    if (!hero) return null;
                    return Array.from(hero.querySelectorAll('li')).map(el => el.textContent.trim())
                        .filter(t => t.startsWith('Episode aired'));
                """)
                if episodeAiredLines is None or len(episodeAiredLines) > 1:
                    raise ScrapingError("could not uniquely determine 'Episode aired' text for " + currentMedia.getIDString() + ": " + str(episodeAiredLines))
                if len(episodeAiredLines) == 1:
                    yearMatch = re.search(r"(\d{4})$", episodeAiredLines[0])
                    if not yearMatch:
                        raise ScrapingError("could not parse a year from 'Episode aired' text for " + currentMedia.getIDString() + ": " + episodeAiredLines[0])
                    scrapedYear = int(yearMatch.group(1))
            else:
                raise ScrapingError("could not find a release year for " + currentMedia.getIDString())

            if scrapedYear is not None:
                if currentMedia.start_year is not None and currentMedia.start_year != scrapedYear:
                    raise ScrapingError("start_year mismatch for " + currentMedia.getIDString() + ": local=" + str(currentMedia.start_year) + " vs scraped=" + str(scrapedYear))
                currentMedia.start_year = scrapedYear
            currentMedia.end_year = None # movies/episodes only; series are not supported

            # rating and vote count
            scoreText = self.browser.execute_script("""
                const el = document.querySelector('[data-testid="hero-rating-bar__aggregate-rating__score"]');
                return el ? el.innerText.trim() : null;
            """)
            voteText = self.browser.execute_script("""
                const el = document.querySelector('[data-testid="rating-histogram-vote-count"]');
                return el ? el.innerText.trim() : null;
            """)

            if scoreText is None and voteText is None:
                currentMedia.rating_mul10 = None
                currentMedia.num_votes = None
            elif scoreText is not None and voteText is not None:
                scoreMatch = re.fullmatch(r"(\d+\.\d)\s*/\s*10", scoreText.replace("\n", ""))
                if not scoreMatch:
                    raise ScrapingError("could not parse rating score '" + scoreText + "' for " + currentMedia.getIDString())
                rating_mul10 = int(scoreMatch.group(1).replace('.', ''))
                if rating_mul10 < 10 or rating_mul10 > 100:
                    raise ScrapingError("rating conversion problem for " + currentMedia.getIDString())
                currentMedia.rating_mul10 = rating_mul10

                voteMatch = re.fullmatch(r"(\d+(?:\.\d+)?)(K|M)?", voteText)
                if not voteMatch:
                    raise ScrapingError("could not parse vote count '" + voteText + "' for " + currentMedia.getIDString())
                voteValue = float(voteMatch.group(1))
                voteSuffix = voteMatch.group(2)
                if voteSuffix == "K":
                    currentMedia.num_votes = round(voteValue * 1_000)
                elif voteSuffix == "M":
                    currentMedia.num_votes = round(voteValue * 1_000_000)
                else:
                    currentMedia.num_votes = round(voteValue)

                if voteSuffix is not None:
                    printAlways("INFO: vote count for " + currentMedia.getIDString() + " is approximate (" + voteText + " ~= " + str(currentMedia.num_votes) + ")")
            else:
                raise ScrapingError("inconsistent rating state for " + currentMedia.getIDString() + ": score=" + str(scoreText) + " votes=" + str(voteText))

            currentMedia.needsOnlineFallback = False

    def __downloadCoverFromLoadedMainPage(self, currentMedia, coverPath):
        """Downloads the highest-quality cover available, assuming the browser is currently
        on currentMedia's IMDb main page. Visits the dedicated poster subpage rather than using
        the main page's own image directly, since the poster subpage serves a larger version."""

        matches = self.browser.execute_script("""
            const re = /^View ’[^’"]+’ Poster$/;

            return Array.from(document.querySelectorAll('[aria-label]'))
                .filter(el => re.test(el.getAttribute('aria-label') || ''))
                .map(el => el.getAttribute('href'));
        """)

        if len(matches) != 1:
            raise ScrapingError("no unique cover tag found")

        # scrape cover page
        self.__navigate("https://www.imdb.com" + matches[0])

        matches = self.browser.execute_script("""
            return Array.from(document.querySelectorAll('[property]'))
                .filter(el => (el.getAttribute('property') || '') === "og:image")
                .map(el => el.getAttribute('content'));
        """)

        if len(matches) != 1:
            raise ScrapingError("no unique cover tag found")

        link_parts = matches[0].rsplit('.', 2)
        if len(link_parts) != 3 or link_parts[2] != "jpg":
            raise ScrapingError("cover link not properly formatted: " + currentMedia.getIDString() + " - " + matches[0])
        cover_direct_link = link_parts[0] + "._V1_.jpg"

        # download cover -- explicit (connect, read) timeout so a stalled connection fails (and gets
        # retried, see _retryOnNetworkError) rather than hanging indefinitely, unlike before
        coverFile = self._retryOnNetworkError(
            "downloading cover for " + currentMedia.getIDString(),
            (requests.exceptions.ConnectionError, requests.exceptions.Timeout, requests.exceptions.ChunkedEncodingError),
            lambda: requests.get(cover_direct_link, allow_redirects=True, timeout=(10, 30)))
        open(coverPath, 'wb').write(coverFile.content)

    def __scrapeInterestChips(self):
        """Scrapes the interests chip list from the currently-loaded title main page.
        Returns a list of (key, name) tuples, key being what the chip's link names: the interest's
        slug ("epic-adventure", the form IMDb's links have now) or, should a link still have the
        older form (/interest/in0000015/), its "in..." id string. Raises on any unexpected structure,
        rather than silently skipping or guessing. NOT the title's complete interests:
        IMDb shows at most 10 chips here -- subgenres first, then genres, then cut off -- so a title
        with many subgenres can be missing some of them and some or all of its genres. Only used as a
        cross-check by __scrapeAllInterests, which reads the complete list."""

        box_count = self.browser.execute_script('return document.querySelectorAll(\'[data-testid="interests"]\').length;')
        if box_count != 1:
            raise ScrapingError("expected exactly one interests block on title page, found " + str(box_count))

        chips = self.browser.execute_script("""
            const box = document.querySelector('[data-testid="interests"]');
            return Array.from(box.querySelectorAll('a')).map(a => ({
                text: a.innerText,
                href: a.getAttribute('href')
            }));
        """)

        if len(chips) == 0:
            raise ScrapingError("interests block present but contains no chips")

        result = []
        seenKeys = set()
        for chip in chips:
            match = re.search(r"^/interest/([^/?#]+)/", chip.get("href") or "")
            if not match:
                raise ScrapingError("interest chip href not properly formatted: " + str(chip.get("href")))
            key = match.group(1)
            name = (chip.get("text") or "").strip()
            if name == "":
                raise ScrapingError("interest chip has empty name: " + key)
            if key in seenKeys:
                raise ScrapingError("duplicate interest chip on page: " + key)
            seenKeys.add(key)
            result.append((key, name))

        return result

    def __scrapeAllInterests(self, expectedIDString):
        """Scrapes the title's COMPLETE interest list -- genres, subgenres and any franchise/language/studio
        interests, as [(imdb_interest_id, name)] (an id is None for a genre only the page's genre list names, see below) -- from the currently-loaded main page's embedded
        __NEXT_DATA__ (mainColumnData.relatedInterests). The visible chip row (see
        __scrapeInterestChips), and the aboveTheFoldData.interests list behind it, are capped at 10
        entries -- subgenres first, then genres -- so a title with many subgenres loses its last
        subgenres and some or all of its genres there; relatedInterests isn't capped (seen with 19
        entries) and carries the interest ids directly -- together with each interest's slug, the
        address of its page (the visible links no longer have the id, only the slug; the ids are only
        in this embedded data, which is why they are read from here: should IMDb take them out of it
        too, the interest tables, keyed by these ids, need a new key -- see the raise below).

        Cross-checked rather than trusted blindly: every visible chip must be in the list (else the
        data's structure isn't what this assumes -> raises), and every genre in aboveTheFoldData.genres
        (the page's separate, names-only genre list) should be too -- one that isn't is returned as
        (None, name), to be resolved to its interest by __classifyChips: IMDb's page sometimes lacks
        genres in its interest list, and the genre list is taken as the reference then. Also checks the embedded data
        really belongs to expectedIDString (a merged/redirected title). Raises on any other
        unexpected structure, rather than silently skipping or guessing."""
        chips = self.__scrapeInterestChips()

        result = self.browser.execute_script("""
            const el = document.getElementById('__NEXT_DATA__');
            if (!el) return {error: 'no __NEXT_DATA__ element on title page'};
            let data;
            try { data = JSON.parse(el.textContent); } catch (e) { return {error: '__NEXT_DATA__ is not valid JSON'}; }
            const pp = data && data.props && data.props.pageProps;
            const atf = pp && pp.aboveTheFoldData;
            const main = pp && pp.mainColumnData;
            if (!atf || !main) return {error: 'no aboveTheFoldData/mainColumnData at props.pageProps in __NEXT_DATA__'};
            if (!main.relatedInterests || !Array.isArray(main.relatedInterests.edges)) return {error: 'no relatedInterests.edges at props.pageProps.mainColumnData in __NEXT_DATA__'};
            if (!('genres' in atf)) return {error: 'no genres key at props.pageProps.aboveTheFoldData in __NEXT_DATA__'};
            if (atf.genres !== null && !Array.isArray(atf.genres.genres)) return {error: 'unexpected structure for aboveTheFoldData.genres in __NEXT_DATA__'};
            return {
                pageId: atf.id,
                mainId: main.id,
                interests: main.relatedInterests.edges.map(e => ({
                    id: e && e.node && e.node.id,
                    slug: e && e.node && e.node.slug,
                    name: e && e.node && e.node.primaryText && e.node.primaryText.text
                })),
                genres: atf.genres === null ? [] : atf.genres.genres.map(g => g && g.text)
            };
        """)
        if not isinstance(result, dict):
            raise ScrapingError("reading the page's interest list returned no data")
        if "error" in result:
            raise ScrapingError(result["error"])
        if result.get("pageId") != expectedIDString or result.get("mainId") != expectedIDString:
            raise ScrapingError("page's embedded data is for " + repr(result.get("pageId")) + "/" + repr(result.get("mainId")) +
                                ", not " + expectedIDString + " (redirected/merged title?)")

        interests = []
        seenIDs = set()
        knownKeys = set() # what a chip's link may name: an interest's slug, or its id string
        for entry in result["interests"]:
            match = re.search(r"^(in\d+)$", entry.get("id") or "")
            name, slug = entry.get("name"), entry.get("slug")
            if not match:
                raise ScrapingError("an interest on " + expectedIDString + " has no 'in...' id in the page's interest list: " + repr(entry) +
                                    " -- if IMDb has stopped giving these ids, the interest tables (keyed by them) need another key")
            if not isinstance(name, str) or name.strip() == "" or not isinstance(slug, str) or slug.strip() == "" or "/" in slug:
                raise ScrapingError("unexpected interest entry on " + expectedIDString + ": " + repr(entry))
            interest_id = parseInterestID(match.group(1))
            if interest_id in seenIDs:
                raise ScrapingError("duplicate interest in the page's interest list on " + expectedIDString + ": " + str(interest_id))
            seenIDs.add(interest_id)
            knownKeys.update((match.group(1), slug))
            self.__interestSlugs[interest_id] = slug
            interests.append((interest_id, name.strip()))

        for chip_key, chip_name in chips:
            if chip_key not in knownKeys:
                raise ScrapingError("interest chip '" + chip_name + "' (" + chip_key + ") on " + expectedIDString +
                                    " is missing from the page's complete interest list")

        # a genre the page's separate genre list names but its interest list lacks (IMDb's page sometimes drops genres from the
        # interest list): the genre list is the reference, so the genre goes on as (None, name) -- no id yet, since finding it
        # needs the interest directory, a page of its own, which this method must not leave the title page for.
        # __classifyChips resolves it (and says so, or that IMDb has no interest for it).
        listedNames = {self.__normalizeInterestName(name) for _, name in interests}
        for genreName in result["genres"]:
            if not isinstance(genreName, str) or genreName.strip() == "":
                raise ScrapingError("unexpected genre entry on " + expectedIDString + ": " + repr(genreName))
            key = self.__normalizeInterestName(genreName)
            if key not in listedNames:
                listedNames.add(key)
                interests.append((None, genreName.strip()))

        return interests

    def __scrapePlotSummary(self):
        """Scrapes the plot summary from the currently-loaded title main page. The page's visible
        plot block can't be used for this: it holds three variants -- plot-xs_to_m, plot-l and
        plot-xl -- shown/hidden by viewport width (headless Chrome ignores the window_size
        requested in __launchBrowser, real viewport ~780x500, so the smallest is what's displayed),
        and each one is an excerpt for a long summary, cut at a different length (~200/~280/~380
        chars) and ending in "..." plus a "Read all" link (whose text ends up inside the block's
        text). The full text is instead read from the page's embedded __NEXT_DATA__ JSON, which is
        what IMDb's own script builds those excerpts from. The DOM's plot-xl variant is used only as
        a cross-check that the JSON text really is the same summary. Returns None for a title that
        has no plot summary on IMDb at all (JSON plot is null): its plot block then holds only an
        "Add a plot in your language" call-to-action link, whose text the old innerText-based
        reading stored as if it were the summary. Raises on any other unexpected structure, rather
        than silently skipping or guessing."""

        box_count = self.browser.execute_script('return document.querySelectorAll(\'[data-testid="plot"]\').length;')
        if box_count != 1:
            raise ScrapingError("expected exactly one plot summary block on title page, found " + str(box_count))

        result = self.browser.execute_script("""
            const el = document.getElementById('__NEXT_DATA__');
            if (!el) return {error: 'no __NEXT_DATA__ element on title page'};
            let data;
            try { data = JSON.parse(el.textContent); } catch (e) { return {error: '__NEXT_DATA__ is not valid JSON'}; }
            const atf = data && data.props && data.props.pageProps && data.props.pageProps.aboveTheFoldData;
            if (!atf || !('plot' in atf)) return {error: 'no plot key at props.pageProps.aboveTheFoldData in __NEXT_DATA__'};
            const dom = document.querySelector('[data-testid="plot"] [data-testid="plot-xl"]');
            const domText = dom ? dom.textContent.trim() : null;
            if (atf.plot === null) return {noPlot: true, dom: domText};
            const text = atf.plot && atf.plot.plotText && atf.plot.plotText.plainText;
            if (typeof text !== 'string') return {error: 'no plotText.plainText at props.pageProps.aboveTheFoldData.plot in __NEXT_DATA__'};
            return {text: text.trim(), dom: domText};
        """)
        if "error" in result:
            raise ScrapingError(result["error"])
        if result.get("noPlot"):
            if result["dom"]:
                raise ScrapingError("IMDb's embedded data says this title has no plot, but the page's plot block shows: " + repr(result["dom"][:60]))
            return None
        plot_summary = result["text"]
        if not plot_summary:
            raise ScrapingError("plot summary present but empty")
        if plot_summary.endswith("Read all"):
            raise ScrapingError("plot summary still looks truncated (ends in 'Read all'): " + plot_summary[-60:])

        # cross-check against the visible plot-xl variant, minus the trailing "... Read all" it gets
        # when it's an excerpt: the full text must start with what's left
        if result["dom"] is None:
            raise ScrapingError("plot summary block has no plot-xl variant to cross-check the embedded text against")
        dom_text = re.sub(r"\s*(?:\.\.\.\s*)?Read all$", "", result["dom"])
        if not plot_summary.startswith(dom_text):
            raise ScrapingError("embedded plot text doesn't match the page's visible plot block: " +
                                 repr(plot_summary[:60]) + " vs " + repr(dom_text[:60]))

        return plot_summary

    def __scrapeLanguagesAndCountries(self, expectedIDString):
        """Scrapes the languages and countries of origin from the currently-loaded title main page's
        Details section, each as an ordered [(code, name), ...] list in IMDb's own order (the first
        language is the title's primary language). Read from the page's embedded __NEXT_DATA__ JSON
        (spokenLanguages / countriesDetails, with IMDb's own codes -- "en", "pl", "cmn", "US", ...;
        "zxx"/"None" for a silent or dialogue-free title), the same source the plot summary is read
        from; the visible Details rows are used only as a cross-check that the JSON says what the
        page shows. A title with none listed yields an empty list (and no visible row). Also checks
        that the embedded data really belongs to expectedIDString (a merged/redirected title would
        otherwise silently be recorded under the wrong id). Raises on any other unexpected structure,
        rather than silently skipping or guessing."""

        raw = self.browser.execute_script("""
            const el = document.getElementById('__NEXT_DATA__');
            if (!el) return {error: 'no __NEXT_DATA__ element on title page'};
            let data;
            try { data = JSON.parse(el.textContent); } catch (e) { return {error: '__NEXT_DATA__ is not valid JSON'}; }
            const m = data && data.props && data.props.pageProps && data.props.pageProps.mainColumnData;
            if (!m) return {error: 'no props.pageProps.mainColumnData in __NEXT_DATA__'};
            if (!('spokenLanguages' in m)) return {error: 'no spokenLanguages key in mainColumnData'};
            if (!('countriesDetails' in m)) return {error: 'no countriesDetails key in mainColumnData'};
            const dom = (id) => { const e = document.querySelector('[data-testid="' + id + '"]'); return e ? e.textContent : null; };
            return {
                pageId: m.id,
                spokenLanguages: m.spokenLanguages,
                countriesDetails: m.countriesDetails,
                domLanguages: dom('title-details-languages'),
                domOrigin: dom('title-details-origin'),
            };
        """)
        if not isinstance(raw, dict):
            raise ScrapingError("reading the Details section returned no data")
        if "error" in raw:
            raise ScrapingError(raw["error"])
        if raw.get("pageId") != expectedIDString:
            raise ScrapingError("page's embedded data is for " + repr(raw.get("pageId")) + ", not " + expectedIDString + " (redirected/merged title?)")

        languages = self.__parseCodeNameList(raw.get("spokenLanguages"), "spokenLanguages", "spoken languages")
        countries = self.__parseCodeNameList(raw.get("countriesDetails"), "countries", "countries of origin")
        self.__checkAgainstVisibleDetailsRow(raw.get("domLanguages"), ("Languages", "Language"), languages, "languages")
        self.__checkAgainstVisibleDetailsRow(raw.get("domOrigin"), ("Countries of origin", "Country of origin"), countries, "countries of origin")
        return languages, countries

    def __warnIfNoLanguageOrCountry(self, currentMedia, languages, countries):
        """Prints a warning when the main page lists no language and/or no country of origin -- a real, if rare,
        IMDb gap (wordless shorts, say) that is otherwise accepted silently as an empty list. For a movie, no
        language also means its cover isn't downloaded automatically (see scrapeMainPages: that needs English as
        the primary language), which is worth knowing before wondering where the cover is."""
        missing = [what for what, items in (("language", languages), ("country of origin", countries)) if not items]
        if not missing:
            return
        warning = "WARNING: " + currentMedia.getIDString() + (" (" + str(currentMedia.original_title) + ")" if currentMedia.original_title else "") + \
                  " lists no " + " and no ".join(missing) + " on its IMDb page"
        if not languages and currentMedia.titleType not in ["localSeries"] + Media.seriesTitleTypes:
            warning += " -- its cover isn't downloaded automatically, add one manually"
        printAlways(warning)

    def __parseCodeNameList(self, container, listKey, what):
        """Normalizes one of IMDb's {"<listKey>": [{"id": ..., "text": ...}, ...]} blocks into an
        ordered [(code, name), ...] list. A null block, or a null/empty list, means "none listed"."""
        if container is None:
            return []
        if not isinstance(container, dict) or listKey not in container:
            raise ScrapingError("unexpected structure for " + what + ": " + repr(container)[:120])
        items = container[listKey]
        if items is None:
            return []
        if not isinstance(items, list):
            raise ScrapingError("unexpected structure for " + what + ": " + repr(items)[:120])
        result = []
        seen = set()
        for item in items:
            if not isinstance(item, dict):
                raise ScrapingError("unexpected " + what + " entry: " + repr(item)[:120])
            code, name = item.get("id"), item.get("text")
            if not isinstance(code, str) or not code.strip() or not isinstance(name, str) or not name.strip():
                raise ScrapingError("unexpected " + what + " entry (need non-empty id and text): " + repr(item)[:120])
            code, name = code.strip(), name.strip()
            if code in seen:
                raise ScrapingError("duplicate " + what + " code on page: " + code)
            seen.add(code)
            result.append((code, name))
        return result

    def __checkAgainstVisibleDetailsRow(self, domText, labels, items, what):
        """The visible Details row must say exactly what the embedded JSON says (its label plus the
        names, run together -- textContent has no separators), or both must agree that there is
        none."""
        if not items:
            if domText is not None:
                raise ScrapingError("embedded data lists no " + what + ", but the page shows: " + repr(domText[:80]))
            return
        if domText is None:
            raise ScrapingError("embedded data lists " + what + " " + str(items) + ", but the page has no such Details row")
        squash = lambda s: re.sub(r"\s+", "", s)
        joinedNames = squash("".join(name for _, name in items))
        if not any(squash(domText) == squash(label) + joinedNames for label in labels):
            raise ScrapingError("visible " + what + " row " + repr(domText[:80]) + " doesn't match the embedded data " + str(items))

    def __resolveLanguageCodes(self, items, isoLanguageLookup):
        """Resolves each (code, name) IMDb's Details section reports (see
        __scrapeLanguagesAndCountries) to its canonical ISO 639-3 code via isoLanguageLookup (see
        DBControl.getIsoLanguageLookup). iso_language_enum is a fixed, complete reference table --
        there's nothing to register, so a code that doesn't resolve is a genuine anomaly (an IMDb
        code outside the standard, or a gap in the ISO table), raised rather than silently minted."""
        resolved = []
        for code, name in items:
            if code not in isoLanguageLookup:
                raise ScrapingError("language code " + repr(code) + " (" + repr(name) + ") is not a recognized ISO 639 code")
            resolved.append(isoLanguageLookup[code])
        return resolved

    def __resolveCountryCodes(self, items, isoCountryLookup):
        """The isoCountryLookup/iso_country_enum analogue of __resolveLanguageCodes -- see
        DBControl.getIsoCountryLookup."""
        resolved = []
        for code, name in items:
            if code not in isoCountryLookup:
                raise ScrapingError("country code " + repr(code) + " (" + repr(name) + ") is not a recognized ISO 3166 code")
            resolved.append(isoCountryLookup[code])
        return resolved

    def __classifyChips(self, chips, knownInterestIDs, knownIgnoredIDs, expectedIDString):
        """Classifies every (imdb_interest_id, name) in chips as a top-level interest (IMDb's hero
        page labels these "Genre" for most, but "Form" for e.g. Documentary/Short and "Style" for
        Anime -- all three are treated identically here, just different IMDb labels for the same
        parentless-interest role), subgenre, language, franchise, or studio, visiting each not-yet-known
        id's IMDb interest page to determine which and scrape its description text. A subgenre's
        parent is NOT necessarily among the same title's other chips (a title can carry a subgenre
        without also being tagged with its parent directly), so the parent's id is resolved against
        IMDb's full interest directory instead. The parent is registered first if it too is new.
        knownInterestIDs is mutated in place.

        Franchise-type interests (e.g. "Evil Dead"), language-type interests (e.g. "German") and
        studio-type interests (e.g. "Searchlight Pictures", not a genre at all) are
        recognized but deliberately ignored -- never attached to the title and never registered in
        interest_enum at all. A franchise relationship is already covered via IMDb connection
        parsing (see MediaConnection); languages come from the Details section instead (see
        __scrapeLanguagesAndCountries), since IMDb only has a language chip for some languages. Only
        the type check runs for them; their description/parent category is never even scraped.
        knownIgnoredIDs is a set of already-seen ignored ids (see DBControl.getAllKnownIgnoredInterestIDs/
        ensureIgnoredInterestExists), mutated in place, so such a chip is only ever classified once
        (an extra IMDb page visit) across all syncs, not just the current one.

        A subgenre's breadcrumb "parent category" text is occasionally not a real, individually
        taggable genre interest's own name -- e.g. "Holiday Comedy"'s breadcrumb reads "Seasonal",
        which doesn't appear anywhere in IMDb's interest directory; IMDb's browse-all-interests page
        uses "Seasonal" purely as a section heading grouping the real "Holiday" genre together with
        its own subgenres, so BREADCRUMB_CATEGORY_ALIASES resolves it to "Holiday" before the normal
        real-genre lookup below runs. Any OTHER breadcrumb text that still doesn't match a real
        genre name is a genuine surprise, not something to guess at or paper over -- see the raise
        below; add another entry to BREADCRUMB_CATEGORY_ALIASES once its real target is known.

        A chip with the id None is a genre that only the page's genre list names (see __scrapeAllInterests): it is
        resolved by name against the interest directory first, with a warning that says it was taken from the genre list --
        or that IMDb has no interest for it. expectedIDString is the title's id, for those warnings.

        Returns (attachedInterestIDs, newInterestRegistrations, newIgnoredRegistrations,
        navigatedAway): attachedInterestIDs are the genre/subgenre ids actually attached to this
        title (for media_interests -- ignored ids are never included); newInterestRegistrations is
        a list of (imdb_interest_id, name, description, parent_imdb_interest_id) tuples;
        newIgnoredRegistrations is a list of (imdb_interest_id, name, type) tuples, type being
        "Franchise", "Language" or "Studio" -- persist via DBControl (see main.py's step 13) in the order
        returned; navigatedAway is True if classifying any chip navigated the browser
        away from the title's own main page (to a /interest/<slug>/ page), False if every chip was
        already known and the browser never left -- callers that need to be back on the main page
        afterwards (e.g. to download the cover) should check this rather than assume either way.

        Raises on any unexpected structure (unknown type, missing description, ambiguous parent,
        more than two genre/subgenre taxonomy levels, or a breadcrumb category that names neither a
        real genre nor a known BREADCRUMB_CATEGORY_ALIASES entry)."""

        attachedInterestIDs = []
        newInterestRegistrations = []
        newIgnoredRegistrations = []
        navigatedAway = False

        # A chip without an id is a genre that only the page's separate genre list names, not its interest list (see
        # __scrapeAllInterests): IMDb's page sometimes lacks genres in the latter, and the genre list is the reference then, so
        # the genre is looked up by name in the interest directory and goes on like any other chip. Said once per genre, with
        # what came of it. A genre without an interest of its own on IMDb (e.g. "Adult") is left out.
        resolved = []
        for chip_id, chip_name in chips:
            if chip_id is not None:
                resolved.append((chip_id, chip_name))
                continue
            if self.__interestNameMap is None:
                navigatedAway = True # the directory is fetched now
            key = self.__normalizeInterestName(chip_name)
            candidates = {interest_id for directoryName, ids in self.__getGlobalInterestNameMap().items()
                          if self.__normalizeInterestName(directoryName) == key for interest_id in ids}
            if len(candidates) != 1:
                printAlways("WARNING: " + expectedIDString + ": IMDb lists '" + chip_name + "' as a genre, but " +
                            ("has no interest for it" if not candidates else "has several interests of that name") +
                            ", so '" + chip_name + "' was not added to this title.")
                continue
            interest_id = next(iter(candidates))
            if any(interest_id == other_id for other_id, _ in chips):
                continue # the interest list has it after all, under another name
            printAlways("WARNING: " + expectedIDString + ": IMDb lists '" + chip_name + "' as a genre in one place, but not among the title's genres and subgenres on its page. '" +
                        chip_name + "' was added to this title anyway, taking the genre list as the reference.")
            resolved.append((interest_id, chip_name))
        chips = resolved

        # a breadcrumb category text that is itself only a display-section heading on IMDb's
        # browse-all-interests page, not a real genre's own name -- see this method's docstring.
        # Deliberately a fixed, explicit mapping rather than a general "mint something and move on"
        # fallback: a breadcrumb that isn't a real genre name AND isn't listed here is a genuine
        # surprise, meant to raise (below) rather than be silently papered over.
        BREADCRUMB_CATEGORY_ALIASES = {"Seasonal": "Holiday"}

        # IMDb labels a top-level (parentless) interest's hero type differently depending on what
        # kind of category it is -- "Genre" for most (Drama, Comedy, ...), but "Form" for things
        # like Documentary/Short and "Style" for Anime. All three behave identically here: no real
        # parent category, registered the same way in interest_enum. A "Style"-type interest's
        # breadcrumb is a self-reference to its own name rather than empty (seen for Anime) -- still
        # not a real parent, so that's tolerated below rather than treated as one.
        topLevelTypes = ("Genre", "Form", "Style")

        # same reasoning as topLevelTypes above, one level down: IMDb labels a parented interest
        # "Subgenre" for most, but "Technique" for e.g. Computer Animation (parent "Animation") --
        # both behave identically here, just different IMDb labels for the same real-parent-category
        # role, and classify() below already normalizes either one to the literal "Subgenre" in its
        # return value, so nothing past this function needs to know which label IMDb actually used.
        subgenreTypes = ("Subgenre", "Technique")

        # recognized, but never attached to a title -- see this method's docstring
        ignoredTypes = ("Franchise", "Language", "Studio")

        def classify(interest_id, name):
            nonlocal navigatedAway
            navigatedAway = True
            # the page's address is its slug, learned with the id (see __interestSlugs); the interest directory knows them all
            if interest_id not in self.__interestSlugs:
                self.__getGlobalInterestNameMap()
            slug = self.__interestSlugs.get(interest_id)
            if slug is None:
                raise ScrapingError("no page address (slug) known for interest " + formatInterestID(interest_id) + " (" + name + ")")
            self.__navigate("https://www.imdb.com/interest/" + slug + "/")

            # the page must be the interest asked for: its embedded data names its id
            pageInterestId = self.browser.execute_script("""
                const el = document.getElementById('__NEXT_DATA__');
                if (!el) return null;
                try {
                    const data = JSON.parse(el.textContent);
                    const interest = data.props.pageProps.interestData;
                    return interest && interest.id || null;
                } catch (e) { return null; }
            """)
            if pageInterestId != formatInterestID(interest_id):
                raise ScrapingError("the page of interest " + formatInterestID(interest_id) + " (" + name + ") at /interest/" + slug + "/ is for " + str(pageInterestId))

            typeText = self.browser.execute_script("""
                const el = document.querySelector('[data-testid="interest-hero-type"]');
                return el ? el.innerText.trim() : null;
            """)
            if typeText not in topLevelTypes + subgenreTypes + ignoredTypes:
                raise ScrapingError("unexpected interest type '" + str(typeText) + "' for " + str(interest_id) + " (" + name + ")")

            if typeText in ignoredTypes:
                return (typeText, None, None)

            categoryTexts = self.browser.execute_script("""
                const header = document.querySelector('[data-testid="interest-hero-header"]');
                if (!header) return null;
                return Array.from(header.querySelectorAll('[data-testid="hero-breadcrumb-category"]')).map(a => a.innerText.trim());
            """)
            if categoryTexts is None:
                raise ScrapingError("interest hero header not found for " + str(interest_id))

            description = self.browser.execute_script("""
                const box = document.querySelector('[data-testid="interest-description-and-chips"]');
                if (!box) return null;
                const descEls = box.querySelectorAll('.ipc-overflowText');
                return descEls.length === 1 ? descEls[0].innerText.trim() : null;
            """)
            if not description:
                raise ScrapingError("could not find description text for interest " + str(interest_id) + " (" + name + ")")

            if typeText in topLevelTypes:
                realParents = set(categoryTexts) - {name}
                if len(realParents) != 0:
                    raise ScrapingError(typeText + "-type interest unexpectedly has a parent category: " + str(interest_id))
                return (typeText, None, description)
            else:
                distinctParents = set(categoryTexts)
                if len(distinctParents) != 1:
                    raise ScrapingError("could not determine a single parent category for subgenre " + str(interest_id) + ": " + str(distinctParents))
                return ("Subgenre", next(iter(distinctParents)), description)

        for chip_id, chip_name in chips:
            if chip_id in knownInterestIDs:
                attachedInterestIDs.append(chip_id)
                continue

            if chip_id in knownIgnoredIDs:
                continue

            typeText, parentName, description = classify(chip_id, chip_name)

            if typeText in ignoredTypes:
                newIgnoredRegistrations.append((chip_id, chip_name, typeText))
                knownIgnoredIDs.add(chip_id)
                continue

            if typeText in topLevelTypes:
                newInterestRegistrations.append((chip_id, chip_name, description, None))
                knownInterestIDs.add(chip_id)
                attachedInterestIDs.append(chip_id)
                continue

            resolvedParentName = BREADCRUMB_CATEGORY_ALIASES.get(parentName, parentName)
            candidates = self.__getGlobalInterestNameMap().get(resolvedParentName)
            if not candidates:
                raise ScrapingError("parent category '" + parentName + "' for subgenre " + str(chip_id) + " (" + chip_name +
                                     ") is not a real, individually taggable genre interest -- add a "
                                     "BREADCRUMB_CATEGORY_ALIASES entry for it once its real target is known")
            if len(candidates) != 1:
                raise ScrapingError("parent genre '" + resolvedParentName + "' for subgenre " + str(chip_id) + " (" + chip_name + ") not uniquely found in IMDb's interest directory: " + str(candidates))
            parent_id = next(iter(candidates))

            if parent_id not in knownInterestIDs:
                parentType, parentParentName, parentDescription = classify(parent_id, resolvedParentName)
                if parentType not in topLevelTypes:
                    raise ScrapingError("expected '" + resolvedParentName + "' to be a top-level genre, but it is a " + parentType)
                newInterestRegistrations.append((parent_id, resolvedParentName, parentDescription, None))
                knownInterestIDs.add(parent_id)

            newInterestRegistrations.append((chip_id, chip_name, description, parent_id))
            knownInterestIDs.add(chip_id)
            attachedInterestIDs.append(chip_id)

        return attachedInterestIDs, newInterestRegistrations, newIgnoredRegistrations, navigatedAway

    @staticmethod
    def __normalizeInterestName(name):
        """Case- and punctuation-insensitive key for matching a genre name from the page's names-only
        genre list ("Reality-TV", "Film-Noir") to the same genre's interest name ("Reality TV", "Film Noir")."""
        return re.sub(r"[^a-z0-9]", "", name.lower())

    def __getGlobalInterestNameMap(self):
        """Lazily fetches and caches IMDb's full interest directory (/interest/all/) as a
        name -> set(imdb_interest_id) map. Used to resolve a subgenre's parent genre name to
        its id, since the parent is not always among the same title's own interest chips.
        Raises if the directory can't be parsed as expected."""

        if self.__interestNameMap is not None:
            return self.__interestNameMap

        self.__navigate("https://www.imdb.com/interest/all/")

        # read from the page's embedded data, not from its links: those have only the slug now, the ids are in the data
        result = self.browser.execute_script("""
            const el = document.getElementById('__NEXT_DATA__');
            if (!el) return {error: 'no __NEXT_DATA__ element on the interest directory'};
            let data;
            try { data = JSON.parse(el.textContent); } catch (e) { return {error: '__NEXT_DATA__ is not valid JSON'}; }
            const categories = data && data.props && data.props.pageProps && data.props.pageProps.interestCategories;
            if (!Array.isArray(categories)) return {error: 'no interestCategories at props.pageProps in __NEXT_DATA__'};
            const entries = [];
            for (const category of categories) {
                const edges = category && category.interests && category.interests.edges;
                if (!Array.isArray(edges)) return {error: 'unexpected structure of an interest category in __NEXT_DATA__'};
                for (const e of edges) {
                    entries.push({
                        id: e && e.node && e.node.id,
                        slug: e && e.node && e.node.slug,
                        name: e && e.node && e.node.primaryText && e.node.primaryText.text
                    });
                }
            }
            return {entries: entries};
        """)
        if not isinstance(result, dict):
            raise ScrapingError("reading the interest directory (/interest/all/) returned no data")
        if "error" in result:
            raise ScrapingError("interest directory (/interest/all/): " + result["error"])
        if len(result["entries"]) == 0:
            raise ScrapingError("IMDb interest directory (/interest/all/) returned no entries")

        nameMap = {}
        slugs = {}
        for entry in result["entries"]:
            match = re.search(r"^(in\d+)$", entry.get("id") or "")
            name, slug = entry.get("name"), entry.get("slug")
            if not match or not isinstance(name, str) or name.strip() == "" or not isinstance(slug, str) or slug.strip() == "" or "/" in slug:
                raise ScrapingError("interest directory entry not properly formatted: " + repr(entry))
            interest_id = parseInterestID(match.group(1))
            nameMap.setdefault(name.strip(), set()).add(interest_id)
            slugs[interest_id] = slug

        self.__interestSlugs.update(slugs)
        self.__interestNameMap = nameMap
        return nameMap

    def __makeThumbnail(self, in_path, out_path):
        with Image.open(in_path) as img:
            img = img.convert("RGB")  # important for WebP

            src_w, src_h = img.size
            target_ratio = self.TARGET_WIDTH / self.TARGET_HEIGHT
            src_ratio = src_w / src_h

            # Schritt 1: Skalieren (ohne Verzerren)
            if src_ratio > target_ratio:
                # Bild ist zu breit → Höhe anpassen
                new_height = self.TARGET_HEIGHT
                new_width = int(new_height * src_ratio)
            else:
                # Bild ist zu hoch → Breite anpassen
                new_width = self.TARGET_WIDTH
                new_height = int(new_width / src_ratio)

            img = img.resize((new_width, new_height), Image.LANCZOS)

            # Schritt 2: Center Crop
            left = (new_width - self.TARGET_WIDTH) / 2
            top = (new_height - self.TARGET_HEIGHT) / 2
            right = left + self.TARGET_WIDTH
            bottom = top + self.TARGET_HEIGHT

            img = img.crop((left, top, right, bottom))

            # Schritt 3: Als WebP speichern
            img.save(out_path, "WEBP", quality=90, method=6)

    def generateThumbnails(self): # generate every missing/outdated thumbnail
        todo = []
        for filename in os.listdir(self.cover_directory):
            if not filename.lower().endswith(".jpg"):
                continue

            in_path = os.path.join(self.cover_directory, filename)
            out_filename = os.path.splitext(filename)[0] + ".webp"
            out_path = os.path.join(self.thumbnail_directory, out_filename)

            if os.path.exists(out_path) and os.path.getmtime(in_path) <= os.path.getmtime(out_path):
                continue
            todo.append((filename, in_path, out_path))

        if len(todo) == 0:
            return

        printDetail("  generating thumbnails...")

        for filename, in_path, out_path in todo:
            if os.path.exists(out_path):
                os.remove(out_path)

            # a corrupt/unreadable cover file is not worth aborting the whole sync over -- thumbnails
            # are a derived, non-critical asset, unlike the structural DB data everything else here
            # fails loudly over -- so this is deliberately caught broadly and just reported
            try:
                self.__makeThumbnail(in_path, out_path)
            except Exception as e:
                printAlways("WARNING: failed to generate thumbnail for " + filename + ": " + str(e))

    def parseMediaConnections(self, mediaDict):

        if len(mediaDict) == 0:
            return mediaDict

        resultDict = {}

        self.__printStepHeader(8, "parsing media connections")

        first = True
        for i, currentMedia in enumerate(mediaDict.values(), 1):

            if first:
                first = False
            else:
                self.__sleep()

            self.__printProgress(i, len(mediaDict), currentMedia)

            # enter medium into result dict
            resultDict[currentMedia.imdb_id] = currentMedia

            # scrape IMDb media movie connections page
            url = "https://www.imdb.com/title/" + currentMedia.getIDString() + "/movieconnections"

            self.__navigate(url)
            soup = BeautifulSoup(self.browser.page_source, 'html.parser')

            if len(soup.find_all("h1", string="Connections")) != 1:
                raise ScrapingError("connection page did not load properly")

            for connection_type in MediaConnection.connectionTypeList:
                content = soup.find_all(attrs={"href": "#"+connection_type})
                if len(content) > 1:
                    raise ScrapingError("multiple results for connection type " + connection_type)
                if len(content) == 0:
                    continue
                elementList = content[0].parent.next_sibling.contents[0]

                if elementList.contents[-1].name != "li": # check whether page needs to be dynamically expanded or not
                    count_dyn = 0

                    # dynamic scraping

                    while True:
                        count_dyn += 1
                        if count_dyn > 5:
                            raise ScrapingError("excessively long loop for page expanding for connection type " + connection_type)

                        element = self.browser.find_element("xpath", "//span[contains(@class, 'single-page-see-more-button-" + connection_type + "')]/button")
                        element.location_once_scrolled_into_view
                        time.sleep(1)
                        self.browser.execute_script("arguments[0].click();", element)
                        time.sleep(3)
                        soup = BeautifulSoup(self.browser.page_source, 'html.parser')

                        content = soup.find_all(attrs={"href": "#"+connection_type})
                        if len(content) != 1:
                            raise ScrapingError("false results for connection type " + connection_type)
                        elementList = content[0].parent.next_sibling.contents[0]

                        if elementList.contents[-1].name == "li": # check whether page needs to be expanded further
                            break

                for element in elementList.children:
                    if element.contents[0].name != "div":
                        raise ScrapingError("connection scraping error")
                    if element.contents[0].contents[0].name != "ul":
                        raise ScrapingError("connection scraping error")
                    if element.contents[0].contents[0].contents[0].name != "div":
                        raise ScrapingError("connection scraping error")
                    if element.contents[0].contents[0].contents[0].contents[0].name != "div":
                        raise ScrapingError("connection scraping error")
                    if element.contents[0].contents[0].contents[0].contents[0].contents[0].name != "p":
                        raise ScrapingError("connection scraping error")
                    if element.contents[0].contents[0].contents[0].contents[0].contents[0].contents[0].name != "a":
                        raise ScrapingError("connection scraping error")

                    targetUrl = element.contents[0].contents[0].contents[0].contents[0].contents[0].contents[0]['href']
                    if targetUrl[0:7] != "/title/":
                        raise ScrapingError("connection scraping error")
                    targetUrl = targetUrl[7:]
                    foreign_imdb_id = targetUrl.split('?')[0]

                    if foreign_imdb_id[-1] == "/":
                        foreign_imdb_id = foreign_imdb_id[:-1]

                    if not re.search("^tt\d{7,8}$", foreign_imdb_id):
                        raise ScrapingError("illegal foreign imdb id " + foreign_imdb_id)

                    # check for duplicate imdb connection entries (it happens)
                    duplicate = False
                    for x in resultDict[currentMedia.imdb_id].mediaConnections:
                        if x.foreign_imdb_id == int(foreign_imdb_id[2:]) and x.connection_type == connection_type:
                            duplicate = True
                            break
                    if duplicate:
                        continue

                    resultDict[currentMedia.imdb_id].mediaConnections.append(MediaConnection(int(foreign_imdb_id[2:]), connection_type))

        return resultDict

    def scrapeFullCredits(self, mediaDict, knownPersonIDs, printHeader=True):
        """For every medium in mediaDict, visits its IMDb fullcredits page and records director/
        writer/actor credits directly onto that medium's own .credits list (see Credit), with
        `ordering` restarting at 1 for each of the three roles independently (the first director is
        1, the first writer is 1, the first actor is 1, ...) rather than running continuously across
        all three, in the page's own per-role order (director(s), then writer(s), then actor(s)).
        "Actor" covers both actors and actresses,
        matching IMDb's own "Cast" section label; every other section on the page (producers,
        composer, etc.) is ignored entirely. Both credited and "(uncredited)" entries are included.
        A Cast section IMDb splits into a primary list plus a "Rest of cast listed alphabetically"
        continuation (rendered as a second, separate sub-list) is scraped as one combined sequence,
        since credit rows are located generically within the whole enclosing section rather than
        by picking out a single expected sub-list.

        A credited person not yet known (not in knownPersonIDs) is minted here as a Person stub --
        name is whatever was scraped from this page, a placeholder until
        ScrapeIMDbOffline.parsePeople resolves the authoritative name.basics.tsv name (see Person).
        knownPersonIDs is mutated in place, mirroring knownInterestIDs elsewhere.
        Returns newPersonRegistrations: a list of such Person stubs, in order of first appearance,
        for the caller to run through ScrapeIMDbOffline.parsePeople and persist before this run's
        write.

        Raises ScrapingError on any unexpected structure (missing person link, an unrecognized
        credits-list-item shape). Also raises if none of director/writer/cast matched anything AND
        the page doesn't show IMDb's own "no full cast & crew" message -- the latter is a real,
        if rare, legitimate state for an obscure title (confirmed via tt1336794), but is otherwise
        indistinguishable from a changed page layout silently yielding zero credits."""

        if len(mediaDict) == 0:
            return []

        if printHeader: # not wanted when called from outside the sync pipeline, see main.py's rescrapeCreditsOfMissingPeople
            self.__printStepHeader(9, "scraping full credits (director/writer/actor)")

        newPersonRegistrations = []
        first = True

        for i, currentMedia in enumerate(mediaDict.values(), 1):
            if first:
                first = False
            else:
                self.__sleep()

            self.__printProgress(i, len(mediaDict), currentMedia)

            self.__navigate("https://www.imdb.com/title/" + currentMedia.getIDString() + "/fullcredits/")
            soup = BeautifulSoup(self.browser.page_source, 'html.parser')

            anyRoleFound = False
            for credit_role, headingText, exactMatch in (
                ("director", "Director", False), # "Director" or "Directors"
                ("writer", "Writer", False),      # "Writer" or "Writers"
                ("actor", "Cast", True),
            ):
                ordering = 0 # restarts for each role -- see this method's docstring
                matchingHeadings = [h for h in soup.find_all("h3") if
                                     (h.get_text(strip=True) == headingText if exactMatch
                                      else h.get_text(strip=True).startswith(headingText))]
                if len(matchingHeadings) == 0:
                    continue # e.g. no credited writer at all -- tolerated, not every title has one
                anyRoleFound = True
                if len(matchingHeadings) > 1:
                    raise ScrapingError("multiple '" + headingText + "' headings found on " + currentMedia.getIDString() + "/fullcredits/")
                section = matchingHeadings[0].find_parent("section")
                if section is None:
                    raise ScrapingError("could not find enclosing section for '" + headingText + "' heading on " + currentMedia.getIDString() + "/fullcredits/")

                for li in section.find_all("li", attrs={"data-testid": "name-credits-list-item"}):
                    # every credits-list-item observed carries the person's name twice (once from
                    # each of two duplicate links IMDb renders), followed optionally by role/detail
                    # text (a character name for cast, a credit qualifier like "original story by &"
                    # for writers, "(uncredited)"/"(voice)" suffixes, etc.) -- reading this generically
                    # via stripped_strings rather than hard-coding which element holds what text is
                    # what lets the same code handle director/writer/cast rows uniformly, split-cast
                    # continuations, and any of these qualifier variants without special-casing them
                    texts = list(li.stripped_strings)
                    if len(texts) < 2 or texts[0] != texts[1]:
                        raise ScrapingError("unexpected credits list item structure on " + currentMedia.getIDString() + "/fullcredits/: " + str(texts))

                    nameLink = li.find("a", href=re.compile(r"^/name/nm\d+/"))
                    if nameLink is None:
                        raise ScrapingError("no person link found in credits list item on " + currentMedia.getIDString() + "/fullcredits/: " + str(texts))
                    person_id = int(re.match(r"^/name/nm(\d+)/", nameLink["href"]).group(1))

                    credit_details = " ".join(texts[2:]) if len(texts) > 2 else None

                    if person_id not in knownPersonIDs:
                        knownPersonIDs.add(person_id)
                        newPersonRegistrations.append(Person(person_id, texts[0]))

                    ordering += 1
                    currentMedia.credits.append(Credit(person_id, ordering, credit_role, credit_details))

            if not anyRoleFound:
                # none of director/writer/cast matched anything -- tolerated ONLY when the page
                # itself explicitly says so (confirmed via tt1336794/tt1337228: IMDb genuinely has no
                # credits at all for some obscure titles, shown as this exact message instead of any
                # of the three sections); otherwise this is indistinguishable from a changed page
                # layout or some other scrape malfunction, so it's not safe to silently record zero
                # credits for it
                if "don't have any full cast & crew for this title yet" not in soup.get_text():
                    raise ScrapingError("no director/writer/cast section found on " + currentMedia.getIDString() +
                                         "/fullcredits/, and the page doesn't show IMDb's own " +
                                         "'no full cast & crew' message either -- possible page structure change")

        return newPersonRegistrations

    def isInDevelopment(self, imdb_id):
        # scrape IMDb media main page. IMDb apparently shows an in-production title's status via
        # one of two independent, coexisting mechanisms depending on the title -- checked here as
        # two separate signals, OR'd together, since neither alone covers every case (confirmed
        # against real occurrences: tt16744566 "Sonic the Hedgehog 4" only has the older badge
        # below, "Post-production"; tt14722868 "10,000 Ships" only has the newer link, "In
        # development: More at IMDbPro"; tt0903747 "Breaking Bad" has neither, a normal released
        # title):
        # 1. the older [data-testid="tm-box-up-title"] badge, matched against a known status
        #    vocabulary (case-sensitive as IMDb renders it here, e.g. "Post-production")
        # 2. the hero subnav's IMDbPro link, which reads plain "IMDbPro" normally but
        #    "<status>: More at IMDbPro" (e.g. "In development: More at IMDbPro", lowercase 'd' --
        #    a different casing convention than #1's vocabulary, treated as a separate signal
        #    rather than folded into the same vocabulary check) when in production; presence of a
        #    colon is the signal, not an exact-vocabulary match
        self.__navigate("https://www.imdb.com/title/tt" + str(imdb_id).zfill(7) + "/")
        soup = BeautifulSoup(self.browser.page_source, 'html.parser')

        expectedValues = {
            "In Development",
            "In Production",
            "Post-production",
            "Pre-production",
            "Coming soon",
            "Completed",
            "Abandoned", # never finished/released, so never getting real rating data either -- see tt6857128
            "Series premiere" # a series' own premiere is imminent/upcoming (like "Coming soon" for a movie) --
                               # confirmed via tt34352214 "Squid Game: America": badge reads "Series premiere"
                               # while the page's own structured production-stage data still says "In
                               # Production" underneath, and it has zero votes -- not actually released yet
        }
        # a returning series' upcoming (non-first) season premiere -- unlike "Series premiere" above,
        # this does NOT mean the title lacks real rating data: seasons before it have already aired
        # and accumulated real votes (confirmed via tt14688458 "Silo", mid-run with seasons 1-3
        # already aired and rated: badge reads "Season 4 premiere" for the upcoming season). So this
        # is recognized but deliberately treated as NOT in development, unlike everything else here
        seasonPremiereRegex = re.compile(r"^Season (\d+) premiere$")

        statusBadge = soup.find("div", attrs={"data-testid": "tm-box-up-title"})
        if statusBadge is not None:
            text = statusBadge.get_text(strip=True)
            if text in expectedValues:
                return True
            match = seasonPremiereRegex.match(text)
            if match is not None and int(match.group(1)) >= 2:
                return False
            raise ScrapingError("unknown production status '" + text + "' for IMDb ID " + str(imdb_id))

        proLink = soup.find(attrs={"data-testid": "hero-subnav-bar-imdb-pro-link"})
        if proLink is None:
            raise ScrapingError("could not find IMDbPro link to determine production status for IMDb ID " + str(imdb_id))
        elif ":" in proLink.get_text(strip=True):
            return True

        return False


    def __sleep(self):
        if self.delay > 0:
            time.sleep(random.randint(self.delay - math.ceil(self.delay / 3), self.delay + math.ceil(self.delay / 3)))
