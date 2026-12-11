import sqlite3
from model.media import Media
from model.mediaversion import MediaVersion
from model.mediaconnection import MediaConnection
from model.person import Person
from model.credit import Credit
from model.exceptions import LocalLibraryError, OfflineDatasetError
from model.verbosity import printDetail
from scraping.isolanguages import seedIsoLanguageEnum, buildLookup
from scraping.isocountries import seedIsoCountryEnum, buildLookup as buildCountryLookup

class DBControl:

    def __init__(self, dbLocation):
        """Initialize db class variables"""
        self.conn = sqlite3.connect(dbLocation)
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.c = self.conn.cursor()

    def close(self):
        """close sqlite3 connection"""
        self.conn.close()

    def transaction(self):
        """Returns a context manager for batching several writes into one atomic commit-or-rollback
        unit, instead of each individual call committing on its own (sqlite3.Connection is already
        a valid context manager -- __exit__ commits on success, rolls back on any exception; this
        just gives callers a named, DBControl-owned way to reach it). Only call the "_NoCommit"
        variant of a method (e.g. _addMultipleMediaNoCommit, _ensurePersonExistsNoCommit) from
        inside this block -- the public, self-committing form (e.g. addMultipleMedia) would
        immediately commit everything so far the moment it exits, since Python's sqlite3 context
        manager doesn't nest. See main.py's step 13/14 for the intended usage."""
        return self.conn

    def createMediaDB(self):
        with self.conn:
            # media table holds both media present in library and those only linked by IMDb connections. differentiator if medium is actually present is subdir not being NULL.
            # covers movies, series, and episodes alike. subdir is not UNIQUE: an episode's subdir is
            # its season folder's path, shared by every sibling episode in that season (see
            # ScrapeLocal.__scrapeSingleSeries) -- ownership is per-episode via imdb_id, not subdir.
            # season_number/episode_number/series_imdb_id are only ever set for episodes (titleType
            # in Media.episodeTitleTypes); NULL there means IMDb has no season/episode number for
            # this episode (never conflated with a real number -- see ScrapeIMDbOffline.parseTitleEpisode).
            # intended_order is also episode-only, but purely local data (a season's optional
            # intended_order.txt, see ScrapeLocal.__scrapeSingleSeason) rather than IMDb-sourced --
            # so unlike season_number/episode_number it's cleared on light-remove, same as
            # media_interests/media_languages/media_countries (see removeSingleMedium)
            self.c.execute("""CREATE TABLE media (
            imdb_id integer NOT NULL,
            title_type_id integer NOT NULL,
            original_title text NOT NULL,
            primary_title text NOT NULL,
            start_year integer NOT NULL,
            end_year integer,
            rating_mul10 integer,
            num_votes integer,
            release_month integer,
            release_day integer,
            subdir text,
            plot_summary text,
            season_number integer,
            episode_number integer,
            series_imdb_id integer,
            intended_order integer,
            PRIMARY KEY (imdb_id),
            FOREIGN KEY (title_type_id)
                REFERENCES title_type_enum (title_type_id)
                    ON UPDATE CASCADE
                    ON DELETE RESTRICT,
            FOREIGN KEY (series_imdb_id)
                REFERENCES media (imdb_id)
                    ON UPDATE CASCADE
                    ON DELETE RESTRICT
            )""")

            # series_imdb_id is a foreign key back into media itself, and lots of queries filter on it
            # (an episode's siblings, a series' episode counts in the web UI, the removal/prune paths).
            # Without an index every one of those is a full scan of media -- and so is the check SQLite
            # runs on every delete/update of a media row to see whether any episode still points at it
            # -- which adds up as the episode catalogs grow. Full index, not partial: SQLite's foreign
            # key checks only use a plain index on the child key.
            self.c.execute("CREATE INDEX idx_media_series_imdb_id ON media (series_imdb_id)")

            # media_interests holds both standard genres and IMDb "interests" (subgenres), differentiated in interest_enum
            # only populated for locally-owned media (subdir NOT NULL); referenced-only media have no entries here.
            # imdb_interest_id is stored as the integer form of IMDb's "inXXXXXXX" id (see imdbinterestid.py)
            self.c.execute("""CREATE TABLE media_interests (
            imdb_id integer NOT NULL,
            imdb_interest_id integer NOT NULL,
            PRIMARY KEY (imdb_id, imdb_interest_id),
            FOREIGN KEY (imdb_id)
                REFERENCES media (imdb_id)
                    ON UPDATE CASCADE
                    ON DELETE CASCADE,
            FOREIGN KEY (imdb_interest_id)
                REFERENCES interest_enum (imdb_interest_id)
                    ON UPDATE CASCADE
                    ON DELETE CASCADE
            )""")

            # keyed by the integer form of IMDb's own interest id (e.g. "in0000076" -> 76).
            # parent_imdb_interest_id is NULL for standard genres and always set for subgenre "interests".
            # populated dynamically as new interests are discovered during online scraping, not pre-seeded.
            self.c.execute("""CREATE TABLE interest_enum (
            imdb_interest_id integer NOT NULL,
            name text NOT NULL,
            description text NOT NULL,
            parent_imdb_interest_id integer,
            PRIMARY KEY (imdb_interest_id),
            FOREIGN KEY (parent_imdb_interest_id)
                REFERENCES interest_enum (imdb_interest_id)
                    ON UPDATE CASCADE
                    ON DELETE RESTRICT
            )""")

            # canonical ISO 639-3 language reference table, pre-seeded in full from the standard's
            # own published code tables (see iso639-3/ and isolanguages.py) -- like iso_country_enum
            # below, nothing is minted here at scrape time, and nothing is ever pruned: it's a fixed,
            # complete standard, not a set of codes this app happens to have seen. iso639_1/iso639_2b/
            # iso639_2t are NULL for the many languages without a code in that particular set (most
            # of them -- only 183 of ~7900 have a 639-1 code). macrolanguage is NULL unless this
            # language is an individual member of a macrolanguage (e.g. "cmn" Mandarin -> "zho"
            # Chinese) -- see DBControl.getIsoLanguageLookup for how IMDb's and MediaInfo's own,
            # differently-grained codes both resolve onto this one table.
            self.c.execute("""CREATE TABLE iso_language_enum (
            iso639_3 text NOT NULL,
            iso639_1 text UNIQUE,
            iso639_2b text UNIQUE,
            iso639_2t text UNIQUE,
            macrolanguage text,
            name text NOT NULL,
            PRIMARY KEY (iso639_3),
            FOREIGN KEY (macrolanguage)
                REFERENCES iso_language_enum (iso639_3)
                    ON UPDATE CASCADE
                    ON DELETE RESTRICT
            )""")
            seedIsoLanguageEnum(self.c)

            # canonical ISO 3166 country reference table, pre-seeded in full from ISO 3166-1
            # (current countries) and ISO 3166-3 (formerly used ones, e.g. "SUHH" for the USSR --
            # see isocountries.py), mirroring iso_language_enum above. country_code is the current
            # alpha_2 for a current country, or the ISO 3166-3 alpha_4 for a historical one.
            # alpha_2/alpha_3/numeric_code are NOT unique -- ISO 3166 itself reuses them (a renamed-
            # in-place country's old and new entries share an alpha_2, and some retired codes were
            # later reassigned to an unrelated new country) -- see isocountries.buildLookup for how
            # that ambiguity is resolved (current always wins over historical).
            self.c.execute("""CREATE TABLE iso_country_enum (
            country_code text NOT NULL,
            alpha_2 text,
            alpha_3 text,
            numeric_code text,
            name text NOT NULL,
            is_historical integer NOT NULL,
            PRIMARY KEY (country_code)
            )""")
            seedIsoCountryEnum(self.c)

            # a title's languages/countries in IMDb's own order -- ordering is 1-based and preserved,
            # since the first language is the title's PRIMARY language (it alone decides e.g. whether
            # a cover is auto-downloaded, see ScrapeIMDbOnline.scrapeMainPages; "zxx" being first
            # makes "zxx" the primary language, no exceptions). A title with no languages/countries
            # listed simply has no rows here. Like media_interests, only ever populated for
            # locally-owned movies and series (subdir NOT NULL); episodes and referenced-only media
            # have none -- an episode's only route to any of this is its parent series' own row, via
            # series_imdb_id. language_code holds the canonical ISO 639-3 code (see
            # DBControl.getIsoLanguageLookup), not necessarily
            # the raw code IMDb's own page showed -- e.g. IMDb's "en" is resolved and stored as "eng".
            self.c.execute("""CREATE TABLE media_languages (
            imdb_id integer NOT NULL,
            ordering integer NOT NULL,
            language_code text NOT NULL,
            PRIMARY KEY (imdb_id, ordering),
            UNIQUE (imdb_id, language_code),
            FOREIGN KEY (imdb_id)
                REFERENCES media (imdb_id)
                    ON UPDATE CASCADE
                    ON DELETE CASCADE,
            FOREIGN KEY (language_code)
                REFERENCES iso_language_enum (iso639_3)
                    ON UPDATE CASCADE
                    ON DELETE RESTRICT
            )""")
            # country_code holds the canonical ISO 3166 code (see DBControl.getIsoCountryLookup),
            # not necessarily the raw code IMDb's own page showed -- e.g. IMDb's historical "AN" is
            # resolved and stored as "ANHH".
            self.c.execute("""CREATE TABLE media_countries (
            imdb_id integer NOT NULL,
            ordering integer NOT NULL,
            country_code text NOT NULL,
            PRIMARY KEY (imdb_id, ordering),
            UNIQUE (imdb_id, country_code),
            FOREIGN KEY (imdb_id)
                REFERENCES media (imdb_id)
                    ON UPDATE CASCADE
                    ON DELETE CASCADE,
            FOREIGN KEY (country_code)
                REFERENCES iso_country_enum (country_code)
                    ON UPDATE CASCADE
                    ON DELETE RESTRICT
            )""")

            self.c.execute("""CREATE TABLE title_type_enum (
            title_type_id integer NOT NULL,
            title_type_name text NOT NULL UNIQUE,
            PRIMARY KEY (title_type_id)
            )""")
            i = 1
            for titleType in Media.movieTitleTypes + Media.seriesTitleTypes + Media.episodeTitleTypes:
                self.c.execute("INSERT INTO title_type_enum VALUES (?, ?)", (i, titleType))
                i += 1

            # video-track fields (format/width/height/HDR/etc.) live directly on this table rather
            # than a separate one-to-one child table, since a file has exactly one video track --
            # unlike audio/subtitles (media_audio_tracks/media_subtitle_tracks below), which are
            # genuinely one-to-many and need their own tables. All of it is populated by
            # ScrapeMediaInfo.analyzeMediaVersion, only ever for a title newly added this sync run.
            self.c.execute("""CREATE TABLE media_versions (
            imdb_id integer NOT NULL,
            filename text NOT NULL,
            source text NOT NULL,
            version text,
            mtime integer,
            duration integer NOT NULL,
            mediainfo_version text,
            format text,
            format_profile text,
            format_level text,
            format_tier text,
            multiview_count integer,
            multiview_layout text,
            hdr_format text,
            hdr_format_version text,
            hdr_format_profile text,
            hdr_format_level text,
            hdr_format_settings text,
            hdr_format_compression text,
            hdr_format_compatibility text,
            variable_bitrate integer,
            bitrate integer,
            bitrate_maximum integer,
            width integer NOT NULL,
            height integer NOT NULL,
            stored_width integer,
            stored_height integer,
            sampled_width integer,
            sampled_height integer,
            pixel_aspect_ratio real,
            display_aspect_ratio real,
            variable_framerate integer,
            frame_rate real,
            frame_rate_num integer,
            frame_rate_den integer,
            color_space text,
            chroma_subsampling text,
            chroma_subsampling_position text,
            bit_depth integer,
            scan_type text,
            language text,
            title text,
            color_description_present integer,
            color_range text,
            color_primaries text,
            transfer_characteristics text,
            matrix_coefficients text,
            mastering_display_color_primaries text,
            mastering_display_luminance_min real,
            mastering_display_luminance_max integer,
            max_cll integer,
            max_fall integer,
            PRIMARY KEY (imdb_id, filename),
            UNIQUE (imdb_id, version),
            FOREIGN KEY (imdb_id)
                REFERENCES media (imdb_id)
                    ON UPDATE CASCADE
                    ON DELETE CASCADE,
            FOREIGN KEY (language)
                REFERENCES iso_language_enum (iso639_3)
                    ON UPDATE CASCADE
                    ON DELETE RESTRICT
            )""")

            # genuinely one-to-many track types (unlike video, see media_versions above) -- one row
            # per audio/subtitle track, keyed by MediaInfo's own "ID" field (unique per file across
            # all track types, not just this one). language is resolved to the canonical ISO 639-3
            # code the same way as media_languages.language_code (see
            # DBControl.getIsoLanguageLookup) -- MediaInfo's own raw value is "2-letter ISO 639-1 if
            # it exists, else 3-letter ISO 639-2, optionally with a '-<ISO 3166-1 country>' suffix
            # (e.g. 'en', 'en-US')" (MediaInfo's own field definition); the optional country suffix is
            # discarded during resolution (see ScrapeMediaInfo), not stored anywhere.
            self.c.execute("""CREATE TABLE media_audio_tracks (
            imdb_id integer NOT NULL,
            filename text NOT NULL,
            track_id integer NOT NULL,
            format text NOT NULL,
            format_commercial text,
            format_settings_mode text,
            format_additional_features text,
            matrix_format text,
            variable_bitrate integer,
            bitrate integer,
            bitrate_maximum integer,
            channels integer,
            matrix_channels integer,
            channel_positions text,
            matrix_channel_positions text,
            channel_layout text,
            sampling_rate integer,
            bit_depth integer,
            lossless integer,
            language text NOT NULL,
            title text,
            default_track integer NOT NULL,
            delay integer NOT NULL,
            PRIMARY KEY (imdb_id, filename, track_id),
            FOREIGN KEY (imdb_id, filename)
                REFERENCES media_versions (imdb_id, filename)
                    ON UPDATE CASCADE
                    ON DELETE CASCADE,
            FOREIGN KEY (language)
                REFERENCES iso_language_enum (iso639_3)
                    ON UPDATE CASCADE
                    ON DELETE RESTRICT
            )""")

            self.c.execute("""CREATE TABLE media_subtitle_tracks (
            imdb_id integer NOT NULL,
            filename text NOT NULL,
            track_id integer NOT NULL,
            format text NOT NULL,
            language text NOT NULL,
            title text,
            default_track integer NOT NULL,
            forced_track integer NOT NULL,
            PRIMARY KEY (imdb_id, filename, track_id),
            FOREIGN KEY (imdb_id, filename)
                REFERENCES media_versions (imdb_id, filename)
                    ON UPDATE CASCADE
                    ON DELETE CASCADE,
            FOREIGN KEY (language)
                REFERENCES iso_language_enum (iso639_3)
                    ON UPDATE CASCADE
                    ON DELETE RESTRICT
            )""")

            # one row per detected/declared cropping reading (the black bars around a file's actual
            # content) -- normally just one (ordering=1), more than one only for a cropping.txt
            # override describing genuinely variable aspect ratio content (e.g. IMAX-expansion
            # scenes); see ScrapeCropping. Pruned automatically via the cascade below, same as
            # media_audio_tracks/media_subtitle_tracks -- no removal code of its own needed anywhere
            self.c.execute("""CREATE TABLE cropping (
            imdb_id integer NOT NULL,
            filename text NOT NULL,
            ordering integer NOT NULL,
            top integer NOT NULL,
            bottom integer NOT NULL,
            left integer NOT NULL,
            right integer NOT NULL,
            PRIMARY KEY (imdb_id, filename, ordering),
            FOREIGN KEY (imdb_id, filename)
                REFERENCES media_versions (imdb_id, filename)
                    ON UPDATE CASCADE
                    ON DELETE CASCADE
            )""")

            # fixed, pre-seeded classification of physical/digital media a mediaVersion's source(s)
            # can come from (see Media.sourceTypeList)
            self.c.execute("""CREATE TABLE source_type_enum (
            source_type_id integer NOT NULL,
            source_type_name text NOT NULL UNIQUE,
            PRIMARY KEY (source_type_id)
            )""")
            i = 1
            for source_type in Media.sourceTypeList:
                self.c.execute("INSERT INTO source_type_enum VALUES (?, ?)", (i, source_type))
                i += 1

            # fixed, pre-seeded structural role a single leaf source plays within a mediaVersion's
            # overall source description (see Media.sourceRoleList)
            self.c.execute("""CREATE TABLE source_role_enum (
            role_id integer NOT NULL,
            role_name text NOT NULL UNIQUE,
            PRIMARY KEY (role_id)
            )""")
            i = 1
            for source_role in Media.sourceRoleList:
                self.c.execute("INSERT INTO source_role_enum VALUES (?, ?)", (i, source_role))
                i += 1

            # web download providers (e.g. "AMZN" -> "Amazon"), sourced from config.WEB_PROVIDERS.
            # Not pre-seeded here; kept in sync additively on every sync instead (see
            # syncWebProvidersFromConfig), so the enum -- not config -- is the actual source of
            # truth: removing a provider from config only stops it being re-affirmed, it doesn't
            # remove it or anything that already references it. web_provider_id is a plain SQLite
            # rowid (we mint these ourselves, unlike interest/language ids which come from IMDb)
            self.c.execute("""CREATE TABLE source_web_provider_enum (
            web_provider_id INTEGER PRIMARY KEY,
            abbreviation text NOT NULL UNIQUE,
            full_name text NOT NULL
            )""")

            # the leaf source(s) that make up a single mediaVersion's provenance. A version with a
            # single plain source has one row (role=main). hybrid/dynhdrhybrid/combined splits use
            # the video/audio/video_base/video_dynhdr roles, one row each. fanres allows more than
            # one row per role (seq disambiguates them), since a fan restoration can blend an
            # arbitrary number of sources for the same role.
            self.c.execute("""CREATE TABLE media_version_sources (
            imdb_id integer NOT NULL,
            filename text NOT NULL,
            role_id integer NOT NULL,
            seq integer NOT NULL,
            source_type_id integer NOT NULL,
            disc_id integer,
            disc_corrected integer,
            kaleidescape_id text,
            web_provider_id integer,
            base_layer integer,
            downmixed integer,
            core integer,
            fanres integer,
            PRIMARY KEY (imdb_id, filename, role_id, seq),
            FOREIGN KEY (imdb_id, filename)
                REFERENCES media_versions (imdb_id, filename)
                    ON UPDATE CASCADE
                    ON DELETE CASCADE,
            FOREIGN KEY (role_id)
                REFERENCES source_role_enum (role_id)
                    ON UPDATE CASCADE
                    ON DELETE RESTRICT,
            FOREIGN KEY (source_type_id)
                REFERENCES source_type_enum (source_type_id)
                    ON UPDATE CASCADE
                    ON DELETE RESTRICT,
            FOREIGN KEY (web_provider_id)
                REFERENCES source_web_provider_enum (web_provider_id)
                    ON UPDATE CASCADE
                    ON DELETE RESTRICT
            )""")

            # is_custom marks a row as user-declared (see customconnections.py) rather than IMDb-
            # scraped -- deliberately NOT part of the primary key: there is only ever one row per
            # (imdb_id, foreign_imdb_id, connection_type_id) regardless of source, this just records
            # which one produced it. Reconciled at the end of every sync run; an is_custom=0 row is
            # never touched by that reconciliation.
            self.c.execute("""CREATE TABLE media_connections (
            imdb_id integer NOT NULL,
            foreign_imdb_id integer NOT NULL,
            connection_type_id integer NOT NULL,
            is_custom integer NOT NULL DEFAULT 0,
            PRIMARY KEY (imdb_id, foreign_imdb_id, connection_type_id),
            FOREIGN KEY (imdb_id)
                REFERENCES media (imdb_id)
                    ON UPDATE CASCADE
                    ON DELETE CASCADE,
            FOREIGN KEY (foreign_imdb_id)
                REFERENCES media (imdb_id)
                    ON UPDATE CASCADE
                    ON DELETE RESTRICT,
            FOREIGN KEY (connection_type_id)
                REFERENCES connection_type_enum (connection_type_id)
                    ON UPDATE CASCADE
                    ON DELETE RESTRICT
            )""")

            # foreign_imdb_id is the child key of an ON DELETE RESTRICT foreign key back into media
            # itself -- same reasoning as idx_media_series_imdb_id above: it's the leftmost column of
            # nothing here (the PK's own automatic index covers imdb_id and (imdb_id, foreign_imdb_id),
            # but not foreign_imdb_id alone), yet it's queried on its own throughout the removal/prune
            # paths (removeSingleMedium, __removeUnneededSeriesEpisodes -- once per episode,
            # _pruneIfOrphanedNoCommit -- once per removed reference and per custom-connection
            # re-validated every sync run, enforceIgnoredAndWontaddIDs), and it's the check SQLite
            # itself runs on every relevant DELETE FROM media regardless. Full index, not partial --
            # same reason as idx_media_series_imdb_id.
            self.c.execute("CREATE INDEX idx_media_connections_foreign_imdb_id ON media_connections (foreign_imdb_id)")

            self.c.execute("""CREATE TABLE connection_type_enum (
            connection_type_id integer NOT NULL,
            connection_type_name text NOT NULL UNIQUE,
            PRIMARY KEY (connection_type_id)
            )""")
            i = 1
            for connection_type in MediaConnection.connectionTypeList:
                self.c.execute("INSERT INTO connection_type_enum VALUES (?, ?)", (i, connection_type))
                i += 1

            # imdb ids deemed not worth cataloguing at all (e.g. an amateur/fan production) -- must
            # never appear in the DB in any form, mainly to keep media_connections free of entries
            # not worth surfacing; kept in sync (non-additively) from config.IGNORED_IDS_PATH (see
            # syncIgnoredAndWontaddIDs/enforceIgnoredAndWontaddIDs)
            self.c.execute("""CREATE TABLE ignored_ids (
            imdb_id integer NOT NULL,
            PRIMARY KEY (imdb_id)
            )""")

            # imdb ids whose existence in the DB is honored (may reside as referenced-only media, or
            # -- for a series specifically, see enforceIgnoredAndWontaddIDs -- even be partially
            # locally owned), but that aren't worth the effort of chasing down locally; mainly used
            # to keep a to-be-added list generated from the DB free of entries not worth adding.
            # Kept in sync (non-additively) from config.WONTADD_IDS_PATH
            self.c.execute("""CREATE TABLE wontadd_ids (
            imdb_id integer NOT NULL,
            PRIMARY KEY (imdb_id)
            )""")

            # imdb interest ids already known to be of a deliberately ignored kind -- franchise-type
            # (e.g. "Evil Dead"), language-type (e.g. "German") and studio-type (e.g. "Searchlight
            # Pictures") chips.
            # None is ever attached to any medium or added to interest_enum: a franchise
            # relationship is already covered via media_connections/MediaConnection, languages
            # come from the Details section instead (media_languages), since IMDb only has a language
            # chip for some languages, and a studio isn't a genre. This table exists purely so such a
            # chip doesn't need to be re-classified (an extra IMDb page visit) on every future sync.
            # Populated additively as new ones are discovered, see ScrapeIMDbOnline.__classifyChips /
            # DBControl.ensureIgnoredInterestExists (or its _NoCommit variant, when batched -- see
            # DBControl.transaction)
            self.c.execute("""CREATE TABLE ignored_interest_ids (
            imdb_interest_id integer NOT NULL,
            PRIMARY KEY (imdb_interest_id)
            )""")

            # people credited (director/writer/actor) on locally-owned media, keyed by the integer
            # form of IMDb's own "nmXXXXXXX" person id. name/birth_year/death_year come from the
            # offline name.basics.tsv dataset (see ScrapeIMDbOffline.parsePeople/refreshPeople), not
            # from the credits scrape itself -- name starts out as whatever was scraped from the
            # credits page and is only overwritten once/if parsePeople resolves the real dataset
            # row (see Person). A person only stays here as long as at least one credits row still
            # references them (see DBControl.__pruneOrphanedPeople).
            self.c.execute("""CREATE TABLE people (
            imdb_id integer NOT NULL,
            name text NOT NULL,
            birth_year integer,
            death_year integer,
            PRIMARY KEY (imdb_id)
            )""")

            self.c.execute("""CREATE TABLE credit_role_enum (
            credit_role_id integer NOT NULL,
            credit_role_name text NOT NULL UNIQUE,
            PRIMARY KEY (credit_role_id)
            )""")
            i = 1
            for credit_role in Credit.creditRoleList:
                self.c.execute("INSERT INTO credit_role_enum VALUES (?, ?)", (i, credit_role))
                i += 1

            # director/writer/actor credits, scraped from a locally-owned medium's own fullcredits
            # page (see ScrapeIMDbOnline.scrapeFullCredits) -- only ever populated for locally-owned
            # movies and episodes (subdir NOT NULL); unlike media_interests, which is series/movie-only
            # and skips episodes entirely, this is the other way around -- series themselves are
            # skipped (their credits are just IMDb's own rollup of their episodes' credits), while
            # episodes are included. ordering is scoped per (imdb_id, role_id) -- the first director
            # is 1, the first writer is 1, the first actor is 1, and so on independently -- rather
            # than one running sequence across all three roles, so it doubles as a natural,
            # always-unique primary key alongside imdb_id and role_id (a person can legitimately
            # appear more than once under the same role for the same medium, e.g. an actor playing a
            # dual role under two separate cast entries -- each still gets its own, distinct
            # ordering within that role).
            self.c.execute("""CREATE TABLE credits (
            imdb_id integer NOT NULL,
            role_id integer NOT NULL,
            ordering integer NOT NULL,
            person_id integer NOT NULL,
            details text,
            PRIMARY KEY (imdb_id, role_id, ordering),
            FOREIGN KEY (imdb_id)
                REFERENCES media (imdb_id)
                    ON UPDATE CASCADE
                    ON DELETE CASCADE,
            FOREIGN KEY (person_id)
                REFERENCES people (imdb_id)
                    ON UPDATE CASCADE
                    ON DELETE RESTRICT,
            FOREIGN KEY (role_id)
                REFERENCES credit_role_enum (credit_role_id)
                    ON UPDATE CASCADE
                    ON DELETE RESTRICT
            )""")

            # every lookup by person -- the web UI's person filter and name search, the "is anything still
            # crediting this person" check of __pruneOrphanedPeople, and SQLite's own foreign-key check on a
            # delete/update of a people row (person_id is ON DELETE RESTRICT) -- was a full scan of credits,
            # whose primary key (imdb_id, role_id, ordering) can't serve it. imdb_id as the second column makes
            # "which titles does this person appear on" answerable from the index alone.
            self.c.execute("CREATE INDEX idx_credits_person ON credits (person_id, imdb_id)")

    def addSingleMediumWoConnections(self, thisMedia):
        # unlike most public methods here, this one manages no transaction of its own -- it's only
        # ever called from _addMultipleMediaNoCommit (via the public addMultipleMedia or as part of
        # a larger caller-managed transaction, see DBControl.transaction), which owns the
        # surrounding "with self.conn:" for the whole batch
        if not isinstance(thisMedia, Media):
            raise TypeError('no media object')
        self.c.execute("SELECT original_title, subdir FROM media WHERE imdb_id = ?", (thisMedia.imdb_id,)) # need to get original_title as well, as otherwise no NULL subdirs will be returned
        data = self.c.fetchall()
        if len(data) == 0:
            self.c.execute("INSERT INTO media VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (thisMedia.imdb_id, self.__getTitleTypeIDByTitleTypeName(thisMedia.titleType), thisMedia.original_title, thisMedia.primary_title, thisMedia.start_year, thisMedia.end_year, thisMedia.rating_mul10, thisMedia.num_votes, thisMedia.release_month, thisMedia.release_day, thisMedia.subdir, thisMedia.plot_summary, thisMedia.season_number, thisMedia.episode_number, thisMedia.series_imdb_id, thisMedia.intended_order))
        elif data[0][1] == None:
            self.c.execute("UPDATE media SET title_type_id=?, original_title=?, primary_title=?, start_year=?, end_year=?, rating_mul10=?, num_votes=?, release_month=?, release_day=?, subdir=?, plot_summary=?, season_number=?, episode_number=?, series_imdb_id=?, intended_order=? WHERE imdb_id=?", (self.__getTitleTypeIDByTitleTypeName(thisMedia.titleType), thisMedia.original_title, thisMedia.primary_title, thisMedia.start_year, thisMedia.end_year, thisMedia.rating_mul10, thisMedia.num_votes, thisMedia.release_month, thisMedia.release_day, thisMedia.subdir, thisMedia.plot_summary, thisMedia.season_number, thisMedia.episode_number, thisMedia.series_imdb_id, thisMedia.intended_order, thisMedia.imdb_id))
        else:
            raise RuntimeError('already existing media object supposed to be newly added: ' + data[0][0])
        for imdb_interest_id in thisMedia.interests:
            self.c.execute("INSERT INTO media_interests VALUES (?, ?)", (thisMedia.imdb_id, imdb_interest_id))
        # languages/countries: the caller must have made sure the enum rows exist first (see main.py's
        # step 13), same FK ordering rule as interests above
        for ordering, language_code in enumerate(thisMedia.languages, start=1):
            self.c.execute("INSERT INTO media_languages VALUES (?, ?, ?)", (thisMedia.imdb_id, ordering, language_code))
        for ordering, country_code in enumerate(thisMedia.countries, start=1):
            self.c.execute("INSERT INTO media_countries VALUES (?, ?, ?)", (thisMedia.imdb_id, ordering, country_code))
        for mediaVersion in thisMedia.mediaVersions:
            # built from explicit column/value lists (rather than a hardcoded run of "?"
            # placeholders, as elsewhere in this file) since this table is wide enough that
            # miscounting placeholders by hand would be an easy, silent mistake
            versionColumns = [
                "imdb_id", "filename", "source", "version", "mtime", "duration", "mediainfo_version",
                "format", "format_profile", "format_level", "format_tier",
                "multiview_count", "multiview_layout",
                "hdr_format", "hdr_format_version", "hdr_format_profile", "hdr_format_level",
                "hdr_format_settings", "hdr_format_compression", "hdr_format_compatibility",
                "variable_bitrate", "bitrate", "bitrate_maximum",
                "width", "height", "stored_width", "stored_height", "sampled_width", "sampled_height",
                "pixel_aspect_ratio", "display_aspect_ratio",
                "variable_framerate", "frame_rate", "frame_rate_num", "frame_rate_den",
                "color_space", "chroma_subsampling", "chroma_subsampling_position", "bit_depth", "scan_type",
                "language", "title",
                "color_description_present", "color_range", "color_primaries",
                "transfer_characteristics", "matrix_coefficients",
                "mastering_display_color_primaries", "mastering_display_luminance_min",
                "mastering_display_luminance_max", "max_cll", "max_fall",
            ]
            versionValues = [
                thisMedia.imdb_id, mediaVersion.filename, mediaVersion.source, mediaVersion.version,
                mediaVersion.mtime, mediaVersion.duration, mediaVersion.mediainfo_version,
                mediaVersion.format, mediaVersion.format_profile, mediaVersion.format_level, mediaVersion.format_tier,
                mediaVersion.multiview_count, mediaVersion.multiview_layout,
                mediaVersion.hdr_format, mediaVersion.hdr_format_version, mediaVersion.hdr_format_profile, mediaVersion.hdr_format_level,
                mediaVersion.hdr_format_settings, mediaVersion.hdr_format_compression, mediaVersion.hdr_format_compatibility,
                mediaVersion.variable_bitrate, mediaVersion.bitrate, mediaVersion.bitrate_maximum,
                mediaVersion.width, mediaVersion.height, mediaVersion.stored_width, mediaVersion.stored_height, mediaVersion.sampled_width, mediaVersion.sampled_height,
                mediaVersion.pixel_aspect_ratio, mediaVersion.display_aspect_ratio,
                mediaVersion.variable_framerate, mediaVersion.frame_rate, mediaVersion.frame_rate_num, mediaVersion.frame_rate_den,
                mediaVersion.color_space, mediaVersion.chroma_subsampling, mediaVersion.chroma_subsampling_position, mediaVersion.bit_depth, mediaVersion.scan_type,
                mediaVersion.language, mediaVersion.title,
                mediaVersion.color_description_present, mediaVersion.color_range, mediaVersion.color_primaries,
                mediaVersion.transfer_characteristics, mediaVersion.matrix_coefficients,
                mediaVersion.mastering_display_color_primaries, mediaVersion.mastering_display_luminance_min,
                mediaVersion.mastering_display_luminance_max, mediaVersion.max_cll, mediaVersion.max_fall,
            ]
            self.c.execute(
                "INSERT INTO media_versions (" + ", ".join(versionColumns) + ") VALUES (" + ", ".join("?" for _ in versionColumns) + ")",
                versionValues
            )
            for source in mediaVersion.sources:
                self.c.execute("INSERT INTO media_version_sources VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (
                    thisMedia.imdb_id,
                    mediaVersion.filename,
                    self.__getSourceRoleIDByName(source.role),
                    source.seq,
                    self.__getSourceTypeIDByName(source.source_type),
                    source.disc_id,
                    int(source.disc_corrected),
                    source.kaleidescape_id,
                    self.__getWebProviderIDByAbbreviation(source.web_provider) if source.web_provider is not None else None,
                    int(source.base_layer),
                    int(source.downmixed),
                    int(source.core),
                    int(source.fanres),
                ))
            for audioTrack in mediaVersion.audioTracks:
                self.c.execute("""INSERT INTO media_audio_tracks (
                    imdb_id, filename, track_id, format, format_commercial, format_settings_mode,
                    format_additional_features, matrix_format, variable_bitrate, bitrate, bitrate_maximum,
                    channels, matrix_channels, channel_positions, matrix_channel_positions, channel_layout,
                    sampling_rate, bit_depth, lossless, language, title, default_track, delay
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", (
                    thisMedia.imdb_id, mediaVersion.filename, audioTrack.track_id, audioTrack.format,
                    audioTrack.format_commercial, audioTrack.format_settings_mode,
                    audioTrack.format_additional_features, audioTrack.matrix_format, audioTrack.variable_bitrate,
                    audioTrack.bitrate, audioTrack.bitrate_maximum,
                    audioTrack.channels, audioTrack.matrix_channels, audioTrack.channel_positions,
                    audioTrack.matrix_channel_positions, audioTrack.channel_layout,
                    audioTrack.sampling_rate, audioTrack.bit_depth, audioTrack.lossless, audioTrack.language,
                    audioTrack.title, audioTrack.default_track, audioTrack.delay,
                ))
            for subtitleTrack in mediaVersion.subtitleTracks:
                self.c.execute("""INSERT INTO media_subtitle_tracks (
                    imdb_id, filename, track_id, format, language, title, default_track, forced_track
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", (
                    thisMedia.imdb_id, mediaVersion.filename, subtitleTrack.track_id, subtitleTrack.format,
                    subtitleTrack.language, subtitleTrack.title, subtitleTrack.default_track, subtitleTrack.forced_track,
                ))
            for ordering, (top, bottom, left, right) in enumerate(mediaVersion.cropping, start=1):
                self.c.execute(
                    "INSERT INTO cropping (imdb_id, filename, ordering, top, bottom, left, right) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (thisMedia.imdb_id, mediaVersion.filename, ordering, top, bottom, left, right)
                )

    def addSingleMediumConnections(self, thisMedia):
        # no transaction of its own -- see addSingleMediumWoConnections
        if not isinstance(thisMedia, Media):
            raise TypeError('no media object')
        for mediaConnection in thisMedia.mediaConnections:
            # is_custom defaults to 0 -- every connection scraped through this path is IMDb-sourced
            self.c.execute("INSERT INTO media_connections (imdb_id, foreign_imdb_id, connection_type_id) VALUES (?, ?, ?)",
                            (thisMedia.imdb_id, mediaConnection.foreign_imdb_id, self.__getConnectionTypeIDByConnectionTypeName(mediaConnection.connection_type)))

    def _isLocallyOwnedNoCommit(self, imdb_id):
        """True if imdb_id exists and is locally owned (subdir NOT NULL); False if it doesn't exist
        at all or is referenced-only. No transaction of its own -- see _addMultipleMediaNoCommit;
        used by main.py's reconcileCustomConnections from inside its own "with db.transaction():"
        block, so (like every other NoCommit method) it must never open/close a transaction of its
        own -- doing so would prematurely commit that block's not-yet-finished writes."""
        self.c.execute("SELECT subdir FROM media WHERE imdb_id=?", (imdb_id,))
        row = self.c.fetchone()
        return row is not None and row[0] is not None

    def _mediaExistsNoCommit(self, imdb_id):
        """True if imdb_id has any row in media at all, owned or referenced-only. No transaction of
        its own -- see _isLocallyOwnedNoCommit."""
        self.c.execute("SELECT 1 FROM media WHERE imdb_id=?", (imdb_id,))
        return self.c.fetchone() is not None

    def _connectionExistsNoCommit(self, imdb_id, foreign_imdb_id, connection_type_name):
        """True if this exact (imdb_id, foreign_imdb_id, connection_type_name) row already exists,
        regardless of is_custom -- used to detect a custom fact that's a harmless duplicate of
        already-real IMDb data (which would otherwise hit the primary key on INSERT). No transaction
        of its own -- see _isLocallyOwnedNoCommit."""
        self.c.execute("""SELECT 1 FROM media_connections mc
            JOIN connection_type_enum ct ON ct.connection_type_id = mc.connection_type_id
            WHERE mc.imdb_id=? AND mc.foreign_imdb_id=? AND ct.connection_type_name=?""",
            (imdb_id, foreign_imdb_id, connection_type_name))
        return self.c.fetchone() is not None

    def _getAllCustomConnectionFactsNoCommit(self):
        """{(imdb_id, foreign_imdb_id, connection_type_name)} for every currently-stored is_custom=1
        row. No transaction of its own -- see _isLocallyOwnedNoCommit."""
        self.c.execute("""SELECT mc.imdb_id, mc.foreign_imdb_id, ct.connection_type_name
            FROM media_connections mc JOIN connection_type_enum ct
            ON ct.connection_type_id = mc.connection_type_id
            WHERE mc.is_custom = 1""")
        return set(self.c.fetchall())

    def _getConnectionEdgesByTypeNoCommit(self, connection_type_names):
        """{(imdb_id, foreign_imdb_id, connection_type_name)} for every currently-stored row (either
        source, is_custom or not) whose type is one of connection_type_names -- the "everything
        already on record" graph that a new custom fact's contradiction/cycle check is validated
        against (see customconnections.py/main.py's reconcileCustomConnections). No transaction of
        its own -- see _isLocallyOwnedNoCommit."""
        placeholders = ",".join("?" for _ in connection_type_names)
        self.c.execute("""SELECT mc.imdb_id, mc.foreign_imdb_id, ct.connection_type_name
            FROM media_connections mc JOIN connection_type_enum ct
            ON ct.connection_type_id = mc.connection_type_id
            WHERE ct.connection_type_name IN (""" + placeholders + ")", tuple(connection_type_names))
        return set(self.c.fetchall())

    def _addCustomConnectionNoCommit(self, imdb_id, foreign_imdb_id, connection_type_name):
        """Inserts one is_custom=1 media_connections row. No transaction of its own -- see
        _addMultipleMediaNoCommit. Caller is responsible for every check (activation, contradiction/
        cycle, ignored-id) -- this just writes."""
        self.c.execute("INSERT INTO media_connections (imdb_id, foreign_imdb_id, connection_type_id, is_custom) VALUES (?, ?, ?, 1)",
                        (imdb_id, foreign_imdb_id, self.__getConnectionTypeIDByConnectionTypeName(connection_type_name)))

    def _removeCustomConnectionNoCommit(self, imdb_id, foreign_imdb_id, connection_type_name):
        """Removes one is_custom=1 media_connections row and prunes its target if that was the last
        thing keeping it around (see _pruneIfOrphanedNoCommit). No transaction of its own."""
        self.c.execute("DELETE FROM media_connections WHERE imdb_id=? AND foreign_imdb_id=? AND connection_type_id=?",
                        (imdb_id, foreign_imdb_id, self.__getConnectionTypeIDByConnectionTypeName(connection_type_name)))
        self._pruneIfOrphanedNoCommit(foreign_imdb_id)

    def addSingleMediumCredits(self, thisMedia):
        # unlike media_connections, a credit only ever references thisMedia.imdb_id itself (never
        # another medium), so -- as long as every credited person's row already exists in people,
        # which _addMultipleMediaNoCommit guarantees by calling this only after main.py has
        # persisted new people -- this has no cross-medium ordering dependency the way
        # addSingleMediumConnections does. No transaction of its own -- see addSingleMediumWoConnections.
        if not isinstance(thisMedia, Media):
            raise TypeError('no media object')
        for credit in thisMedia.credits:
            self.c.execute("INSERT INTO credits VALUES (?, ?, ?, ?, ?)", (thisMedia.imdb_id, self.__getCreditRoleIDByCreditRoleName(credit.credit_role), credit.ordering, credit.person_id, credit.credit_details))

    def getCreditedMediaIDs(self, person_ids):
        """Set of the imdb_ids of every medium that has a credit for any of the given people."""
        person_ids = list(person_ids)
        result = set()
        with self.conn:
            for i in range(0, len(person_ids), 500):
                batch = person_ids[i:i + 500]
                self.c.execute("SELECT DISTINCT imdb_id FROM credits WHERE person_id IN (" + ",".join("?" for _ in batch) + ")", batch)
                result.update(row[0] for row in self.c.fetchall())
        return result

    def replaceCredits(self, mediaDict, newPeopleDict):
        """Replaces the credits of every medium in mediaDict with the ones on its Media object (see
        ScrapeIMDbOnline.scrapeFullCredits), in ONE transaction: the old credits are removed, the
        people the new scrape discovered (newPeopleDict, {imdb_id: Person}) and the new credits are
        written, and only then are the people who were on the old credits pruned if nothing credits
        them any more -- pruning last keeps everyone who is still credited (they would otherwise be
        deleted and re-created, losing the resolved name/birth/death years). An interruption leaves
        the old credits untouched. Returns the set of people that were removed from people."""
        with self.conn:
            oldPersonIDs = set()
            for imdb_id in mediaDict:
                self.c.execute("SELECT person_id FROM credits WHERE imdb_id=?", (imdb_id,))
                oldPersonIDs.update(row[0] for row in self.c.fetchall())
                self.c.execute("DELETE FROM credits WHERE imdb_id=?", (imdb_id,))
            for person in newPeopleDict.values():
                self._ensurePersonExistsNoCommit(person)
            for media in mediaDict.values():
                self.addSingleMediumCredits(media)
            self.__pruneOrphanedPeople(oldPersonIDs)
            removed = set()
            for person_id in oldPersonIDs:
                self.c.execute("SELECT 1 FROM people WHERE imdb_id=?", (person_id,))
                if self.c.fetchone() is None:
                    removed.add(person_id)
            return removed

    def addMultipleMedia(self, mediaDict):
        """Public, self-committing entry point -- safe to call standalone (see refreshTitleData).
        For a caller that needs this batched atomically alongside other writes (see main.py's
        step 13/14), use _addMultipleMediaNoCommit directly inside a "with db.transaction():"
        block instead."""
        with self.conn:
            self._addMultipleMediaNoCommit(mediaDict)

    def _addMultipleMediaNoCommit(self, mediaDict): # media, connections and credits must be separated, so that foreign constraints are always fulfilled during db entry
        # a series must exist before any of its episodes are inserted (series_imdb_id's FK); the
        # caller's dict order doesn't guarantee this -- a referenced-only episode of a brand-new
        # series can end up ordered before that series' own stub entry (its stub is only appended
        # once the episode is found to need it). Sorting movies/series (series_imdb_id is None)
        # ahead of episodes here guarantees the dependency regardless of insertion order.
        for x in sorted(mediaDict.values(), key=lambda m: m.series_imdb_id is not None):
            self.addSingleMediumWoConnections(x)
        for x in mediaDict.values():
            self.addSingleMediumConnections(x)
        for x in mediaDict.values():
            self.addSingleMediumCredits(x)

    def removeMultipleMedia(self, removedDict):
        for x in removedDict.values():
            self.removeSingleMedium(x)

    def removeSingleMedium(self, mediumToRemove):
        with self.conn:
            #1. save all connections FROM mediumToRemove to list referencesToRemove -- removal
            # itself is deferred to #2a below, since it's only actually needed there (media_versions/
            # media_connections cascade for free in #2b's full removal, see its own comment)
            self.c.execute("SELECT imdb_id, foreign_imdb_id FROM media_connections WHERE imdb_id=?", (mediumToRemove.imdb_id,))
            referencesToRemove = self.c.fetchall()

            #2. check whether there are any connections TO mediumToRemove
            self.c.execute("SELECT * FROM media_connections WHERE foreign_imdb_id=?", (mediumToRemove.imdb_id,))
            remainingConnections = self.c.fetchall()

            # a series can't be safely deleted while it still has an episode that's owned or
            # referenced (series_imdb_id's FK requires the series row to exist); clean up any
            # no-longer-needed episodes first (no-op if mediumToRemove isn't a series), and treat
            # the series as still-referenced if any episode remains afterward
            seriesHasNeededEpisodes = not self.__removeUnneededSeriesEpisodes(mediumToRemove.imdb_id)

            # an episode of a series that's still locally owned stays behind as a referenced-only
            # stub even if nothing references it -- an owned series' DB catalog is meant to list
            # every episode IMDb knows (see main.py step 14), and only the next sync that touches
            # the series or the next --refresh would otherwise bring this one back. Checked against
            # the parent's CURRENT state, so if the series itself was already removed earlier in the
            # same batch this is false and the episode goes away entirely; and if the series is
            # removed afterwards instead, __removeUnneededSeriesEpisodes deletes the leftover stub
            parentSeriesStillOwned = False
            if mediumToRemove.series_imdb_id is not None:
                self.c.execute("SELECT subdir FROM media WHERE imdb_id=?", (mediumToRemove.series_imdb_id,))
                parentRow = self.c.fetchone()
                parentSeriesStillOwned = parentRow is not None and parentRow[0] is not None

            # capture mediumToRemove's current interests and credited people before they're removed,
            # so anything left with no remaining attachments afterward can be pruned -- languages/
            # countries aren't captured here anymore: iso_language_enum/iso_country_enum are fixed
            # reference tables, nothing to prune (see DBControl.createMediaDB)
            self.c.execute("SELECT imdb_interest_id FROM media_interests WHERE imdb_id=?", (mediumToRemove.imdb_id,))
            affectedInterestIDs = [row[0] for row in self.c.fetchall()]
            self.c.execute("SELECT person_id FROM credits WHERE imdb_id=?", (mediumToRemove.imdb_id,))
            affectedPersonIDs = [row[0] for row in self.c.fetchall()]

            #2a. if yes (referenced, has needed episodes, or is an episode of a still-owned series --
            # see parentSeriesStillOwned above): only "light-remove" mediumToRemove (remove subdir, media_versions,
            # connections FROM it, interests, languages, countries, credits, intended episode order,
            # manually-entered release day/month, and plot summary -- every one of these either only
            # ever gets populated by local-file/online scraping of a locally-owned title (subdir/
            # plot_summary/languages/countries/intended_order), or is purely local, manually-
            # entered data (release_month/release_day, see Media.__init__), so none of it is valid
            # once no longer locally owned. Unlike title_type_id/original_title/primary_title/
            # start_year/end_year/rating_mul10/num_votes/season_number/episode_number/series_imdb_id,
            # which all come from the offline dataset and stay valid (and get refreshed) regardless
            # of ownership -- those are deliberately left untouched here. The media row itself
            # survives here, so none of this happens via cascade -- unlike #2b below, every removal
            # has to be explicit.
            if len(remainingConnections) != 0 or seriesHasNeededEpisodes or parentSeriesStillOwned:
                if len(remainingConnections) != 0 or seriesHasNeededEpisodes:
                    printDetail("Removing " + mediumToRemove.original_title + " from DB as local medium (still being referenced)")
                else:
                    printDetail("Removing " + mediumToRemove.original_title + " from DB as local medium (kept as a stub of its still-owned series)")
                self.c.execute("UPDATE media SET subdir = NULL, intended_order = NULL, release_month = NULL, release_day = NULL, plot_summary = NULL WHERE imdb_id=?", (mediumToRemove.imdb_id,))
                self.c.execute("DELETE FROM media_versions WHERE imdb_id=?", (mediumToRemove.imdb_id,))
                self.c.execute("DELETE FROM media_connections WHERE imdb_id=?", (mediumToRemove.imdb_id,))
                self.c.execute("DELETE FROM media_interests WHERE imdb_id=?", (mediumToRemove.imdb_id,))
                self.c.execute("DELETE FROM media_languages WHERE imdb_id=?", (mediumToRemove.imdb_id,))
                self.c.execute("DELETE FROM media_countries WHERE imdb_id=?", (mediumToRemove.imdb_id,))
                self.c.execute("DELETE FROM credits WHERE imdb_id=?", (mediumToRemove.imdb_id,))

            #2b. if no: remove media entry (media_versions/media_connections/media_interests/
            # media_languages/media_countries/credits rows are all removed via ON DELETE CASCADE)
            else:
                printDetail("Removing " + mediumToRemove.original_title + " from DB")
                self.c.execute("DELETE FROM media WHERE imdb_id=?", (mediumToRemove.imdb_id,))

            self.__pruneOrphanedInterests(affectedInterestIDs)
            self.__pruneOrphanedPeople(affectedPersonIDs)

            # if mediumToRemove was itself an episode, its parent series might now be orphaned
            if mediumToRemove.series_imdb_id is not None:
                self._pruneIfOrphanedNoCommit(mediumToRemove.series_imdb_id)

            #3. for all x in list referencesToRemove: prune each former outgoing connection's
            # target, now that this connection to it is gone -- see _pruneIfOrphanedNoCommit
            for x in referencesToRemove:
                self._pruneIfOrphanedNoCommit(x[1])

    def removeVanishedEpisode(self, episodeMedium):
        """Removes an episode that a fresh title.episode.tsv scan no longer lists at all (e.g. an
        announced season got cancelled) -- called only for a non-owned episode; an owned one raises
        before ever reaching this. Unlike removeSingleMedium's light-remove, this raises
        OfflineDatasetError if anything still references the episode: IMDb itself no longer
        considers it to exist, so anything in our DB still pointing at it is a genuine
        inconsistency to surface, not something to quietly preserve as a stub."""
        with self.conn:
            self.c.execute("SELECT * FROM media_connections WHERE foreign_imdb_id=?", (episodeMedium.imdb_id,))
            if len(self.c.fetchall()) != 0:
                raise OfflineDatasetError("episode " + episodeMedium.getIDString() + " (" + str(episodeMedium.original_title) +
                                           ") is no longer listed in title.episode.tsv, but is still referenced by other media")
            # labelled by position and series, never by the episode's own title -- a referenced-only
            # stub's title is often just the generic "Episode S01E07"-style placeholder (see
            # ScrapeIMDbOffline.__applyTitles), which says nothing about which series it belonged to
            seriesTitle = None
            if episodeMedium.series_imdb_id is not None:
                self.c.execute("SELECT original_title FROM media WHERE imdb_id=?", (episodeMedium.series_imdb_id,))
                seriesRow = self.c.fetchone()
                seriesTitle = seriesRow[0] if seriesRow is not None else "tt" + str(episodeMedium.series_imdb_id).zfill(7)
            episodeLabel = ("S" + str(episodeMedium.season_number).zfill(2) + "E" + str(episodeMedium.episode_number).zfill(2)
                            if episodeMedium.season_number is not None else episodeMedium.getIDString())
            printDetail("Removing episode " + episodeLabel + (" of " + str(seriesTitle) if seriesTitle is not None else "") +
                        " from DB (no longer listed in title.episode.tsv)")
            self.c.execute("DELETE FROM media WHERE imdb_id=?", (episodeMedium.imdb_id,)) # media_connections rows removed via ON DELETE CASCADE
            if episodeMedium.series_imdb_id is not None:
                self._pruneIfOrphanedNoCommit(episodeMedium.series_imdb_id)

    def refreshRatings(self, mediaDict):
        with self.conn:
            for imdbID, media in mediaDict.items():
                self.c.execute("UPDATE media SET rating_mul10=?, num_votes=? WHERE imdb_id=?", (media.rating_mul10, media.num_votes, imdbID))

    def refreshEpisodeNumbering(self, mediaDict):
        """Writes back season_number/episode_number for every episode in mediaDict -- paired with
        main.py's refreshTitleData, which detects an already-known episode whose position in the
        offline dataset no longer matches what's stored (an IMDb renumbering/correction) and updates
        the in-memory Media object before calling this. Only ever called for referenced-only episodes
        in practice -- a locally-owned one is deliberately left stale instead (see refreshTitleData's
        own comment for why), so this itself has no ownership-based rule of its own; a given position
        is always just written through."""
        with self.conn:
            for imdbID, media in mediaDict.items():
                self.c.execute("UPDATE media SET season_number=?, episode_number=? WHERE imdb_id=?", (media.season_number, media.episode_number, imdbID))

    def refreshTitleBasics(self, mediaDict):
        """Writes back the fields ScrapeIMDbOffline.refreshTitleFields may have updated in place --
        titleType, primary_title, original_title, end_year, start_year. start_year is included
        because it's no longer always immutable during a refresh: it stays fixed for a locally-owned
        movie/series (refreshTitleFields raises before this would ever see a differing value there),
        but an episode or a referenced-only title's start_year can legitimately change (silently
        updated, not raised -- see __insertTitleBasicsRefresh), and that new value needs to actually
        land in the DB, not just live in the in-memory Media object for this run."""
        with self.conn:
            for imdbID, media in mediaDict.items():
                self.c.execute("UPDATE media SET title_type_id=?, original_title=?, primary_title=?, end_year=?, start_year=? WHERE imdb_id=?",
                                (self.__getTitleTypeIDByTitleTypeName(media.titleType), media.original_title, media.primary_title, media.end_year, media.start_year, imdbID))

    def refreshPeople(self, peopleDict):
        """Writes back name/birth_year/death_year for every Person in peopleDict -- the people
        analogue of refreshTitleBasics, paired with ScrapeIMDbOffline.refreshPeople."""
        with self.conn:
            for imdbID, person in peopleDict.items():
                self.c.execute("UPDATE people SET name=?, birth_year=?, death_year=? WHERE imdb_id=?",
                                (person.name, person.birth_year, person.death_year, imdbID))

    def getAllMediaIDs(self):
        # public, self-committing -- see _getAllMediaIDsNoCommit for the variant used inside a
        # caller-managed "with db.transaction():" block (see main.py's step 13/14), needed there
        # since this needs to see that same transaction's own not-yet-committed writes
        with self.conn:
            return self._getAllMediaIDsNoCommit()

    def _getAllMediaIDsNoCommit(self):
        self.c.execute("SELECT imdb_id FROM media")
        return(self.c.fetchall())

    def getAllLocallyOwnedMediaIDs(self):
        """Like getAllMediaIDs, but only ids that are genuinely locally owned (subdir IS NOT NULL)
        right now -- unlike getAllMediaIDs, a referenced-only stub row doesn't count. Used where
        "does a row exist" isn't a strong enough test, e.g. main.py's readySeries check: a series
        can end up with a bare referenced-only stub row mid-sync (see step 10's connection-target
        fallback) despite being locally owned, and shouldn't be mistaken for actually being ready.
        Public, self-committing -- see getAllMediaIDs for the NoCommit-variant convention."""
        with self.conn:
            return self._getAllLocallyOwnedMediaIDsNoCommit()

    def _getAllLocallyOwnedMediaIDsNoCommit(self):
        self.c.execute("SELECT imdb_id FROM media WHERE subdir IS NOT NULL")
        return(self.c.fetchall())

    def getLocallyOwnedEpisodeAtPosition(self, series_imdb_id, season_number, episode_number, excluding_imdb_id):
        """The imdb_id of whichever OTHER locally-owned episode (if any) already occupies this exact
        (series, season, episode) position -- used by main.py step 2 to detect an IMDb renumbering/
        correction that reassigned a season/episode slot to a different id since this local file was
        last resolved: without this check, a local file still named after the OLD position would
        otherwise get silently reattached to whatever id now claims that slot, misattributing the
        file to the wrong episode (see main.py step 2's own comment for the full scenario).
        excluding_imdb_id is the id this local file just resolved to this run -- excluded so a file
        that's always correctly resolved to the same id doesn't flag itself. Public, self-committing:
        called before any transaction is open this early in a sync."""
        with self.conn:
            self.c.execute("""SELECT imdb_id FROM media WHERE series_imdb_id=? AND season_number=? AND episode_number=?
                AND subdir IS NOT NULL AND imdb_id != ?""", (series_imdb_id, season_number, episode_number, excluding_imdb_id))
            row = self.c.fetchone()
            return row[0] if row is not None else None

    def getDictWithImdbIDs(self):
        dbResult = self.getAllMediaIDs()
        resultDict = {}
        for entry in dbResult:
            resultDict[entry[0]] = Media(None, None, entry[0])
        return(resultDict)

    def getAllKnownInterestIDs(self):
        """Set of all IMDb interest ids already present in interest_enum (both genres and subgenres)."""
        with self.conn:
            self.c.execute("SELECT imdb_interest_id FROM interest_enum")
            return set(row[0] for row in self.c.fetchall())

    def getMediaIDsWithInterests(self):
        """Set of imdb_ids that already have at least one media_interests row."""
        with self.conn:
            self.c.execute("SELECT DISTINCT imdb_id FROM media_interests")
            return set(row[0] for row in self.c.fetchall())

    def ensureInterestExists(self, imdb_interest_id, name, description, parent_imdb_interest_id=None):
        """Insert a newly-discovered interest (genre or subgenre) into interest_enum if not already
        known. Public, self-committing -- for a caller batching this atomically alongside other
        writes (see main.py's step 13/14), use _ensureInterestExistsNoCommit inside a
        "with db.transaction():" block instead."""
        with self.conn:
            self._ensureInterestExistsNoCommit(imdb_interest_id, name, description, parent_imdb_interest_id)

    def _ensureInterestExistsNoCommit(self, imdb_interest_id, name, description, parent_imdb_interest_id=None):
        self.c.execute("INSERT OR IGNORE INTO interest_enum VALUES (?, ?, ?, ?)", (imdb_interest_id, name, description, parent_imdb_interest_id))

    def getIsoLanguageLookup(self):
        """{raw_code: canonical iso639_3 code} for resolving a language code from either IMDb's or
        MediaInfo's own code conventions (ISO 639-1, 639-2 bibliographic or terminologic, or 639-3
        directly) to one canonical key. See isolanguages.buildLookup."""
        with self.conn:
            return buildLookup(self.c)

    def getIsoCountryLookup(self):
        """{raw_code: canonical country_code} for resolving a country code from IMDb's own code
        conventions (current ISO 3166-1, formerly-used ISO 3166-3, or the handful of non-standard
        codes IMDb itself uses) to one canonical key. See isocountries.buildLookup."""
        with self.conn:
            return buildCountryLookup(self.c)

    def getLocallyOwnedMovieIDsWithEnglishPrimaryLanguage(self):
        """Set of imdb_ids for locally-owned movies (subdir IS NOT NULL, title_type_name in
        Media.movieTitleTypes -- i.e. not a series or episode) whose primary language (the
        media_languages row with ordering 1) is English ("eng", the canonical ISO 639-3 code -- see
        getIsoLanguageLookup). The only movies whose cover may be
        auto-downloaded: a cover is only ever fetched automatically if a primary language exists AND
        is English -- see ScrapeIMDbOnline.scrapeMainPages. Queries the DB directly rather than
        trusting a freshly-rescanned Media object's in-memory languages, which is empty for any
        title not newly scraped this run (and a title merely found on disk, but not yet added to
        the DB, has had no language scraped at all, so it correctly isn't in this set either).
        Used by main.py's cover-backfill step."""
        return self.__getLocallyOwnedMovieIDsByEnglishPrimaryLanguage(True)

    def getLocallyOwnedMovieIDsWithoutEnglishPrimaryLanguage(self):
        """The complement of getLocallyOwnedMovieIDsWithEnglishPrimaryLanguage among locally-owned
        movies: primary language not English, or no language listed at all. These get the same
        manual-only cover treatment as series -- main.py's warning for a missing cover uses this."""
        return self.__getLocallyOwnedMovieIDsByEnglishPrimaryLanguage(False)

    def __getLocallyOwnedMovieIDsByEnglishPrimaryLanguage(self, englishPrimary):
        with self.conn:
            self.c.execute("""SELECT m.imdb_id FROM media m
                JOIN title_type_enum tt ON m.title_type_id = tt.title_type_id
                WHERE m.subdir IS NOT NULL
                AND tt.title_type_name IN (""" + ",".join("?" for _ in Media.movieTitleTypes) + """)
                AND """ + ("" if englishPrimary else "NOT ") + """EXISTS (
                    SELECT 1 FROM media_languages ml
                    WHERE ml.imdb_id = m.imdb_id AND ml.ordering = 1 AND ml.language_code = 'eng')""",
                tuple(Media.movieTitleTypes))
            return set(row[0] for row in self.c.fetchall())

    def getLocallyOwnedSeriesIDs(self):
        """Set of imdb_ids for locally-owned series (subdir IS NOT NULL, title_type_name in
        Media.seriesTitleTypes). Queries the DB directly rather than trusting a freshly-rescanned
        Media object's in-memory titleType, which stays "localSeries" (the local-scan placeholder)
        for any series not newly processed this run -- including one merely discovered on disk this
        run but not yet actually added to the DB (e.g. excluded by the scrape budget), which isn't
        locally owned in any DB sense yet and shouldn't be treated as if it were. Used by main.py's
        cover-backfill step, mirroring getLocallyOwnedMovieIDsWithoutEnglishPrimaryLanguage's
        identical reasoning for movies."""
        with self.conn:
            self.c.execute("""SELECT m.imdb_id FROM media m
                JOIN title_type_enum tt ON m.title_type_id = tt.title_type_id
                WHERE m.subdir IS NOT NULL
                AND tt.title_type_name IN (""" + ",".join("?" for _ in Media.seriesTitleTypes) + ")",
                tuple(Media.seriesTitleTypes))
            return set(row[0] for row in self.c.fetchall())

    def getAllKnownPersonIDs(self):
        """Set of all person imdb_ids already present in people."""
        with self.conn:
            self.c.execute("SELECT imdb_id FROM people")
            return set(row[0] for row in self.c.fetchall())

    def ensurePersonExists(self, person):
        """Insert a newly-discovered person into people if not already known. Takes a Person object
        (rather than plain fields, unlike ensureInterestExists) since a person
        always carries all three fields together, resolved as a unit by
        ScrapeIMDbOffline.parsePeople before this is ever called. Public, self-committing -- see
        ensureInterestExists for the NoCommit-variant convention."""
        with self.conn:
            self._ensurePersonExistsNoCommit(person)

    def _ensurePersonExistsNoCommit(self, person):
        self.c.execute("INSERT OR IGNORE INTO people VALUES (?, ?, ?, ?)", (person.imdb_id, person.name, person.birth_year, person.death_year))

    def getAllPersonObjects(self):
        """All people currently in the DB, as {imdb_id: Person} -- used by refreshTitleData to
        refresh name/birth_year/death_year against the current name.basics.tsv."""
        with self.conn:
            self.c.execute("SELECT imdb_id, name, birth_year, death_year FROM people")
            result = {}
            for imdb_id, name, birth_year, death_year in self.c.fetchall():
                person = Person(imdb_id, name)
                person.birth_year = birth_year
                person.death_year = death_year
                result[imdb_id] = person
            return result

    def getAllKnownIgnoredInterestIDs(self):
        """Set of all IMDb interest ids already known to be of a deliberately ignored kind --
        franchise-, language- or studio-type (in ignored_interest_ids -- see ScrapeIMDbOnline.__classifyChips)."""
        with self.conn:
            self.c.execute("SELECT imdb_interest_id FROM ignored_interest_ids")
            return set(row[0] for row in self.c.fetchall())

    def ensureIgnoredInterestExists(self, imdb_interest_id):
        """Records a newly-discovered franchise-, language- or studio-type interest id into
        ignored_interest_ids if not already known, so it's skipped without re-classification on
        future syncs. Public, self-committing -- see ensureInterestExists for the NoCommit-variant
        convention."""
        with self.conn:
            self._ensureIgnoredInterestExistsNoCommit(imdb_interest_id)

    def _ensureIgnoredInterestExistsNoCommit(self, imdb_interest_id):
        self.c.execute("INSERT OR IGNORE INTO ignored_interest_ids VALUES (?)", (imdb_interest_id,))

    def syncWebProvidersFromConfig(self, web_providers):
        """Additively syncs source_web_provider_enum from a {abbreviation: full_name} dict (see
        config.WEB_PROVIDERS). Only ever inserts; never updates or removes an existing row, so the
        enum -- not config -- remains the actual source of truth (see createMediaDB's comment on
        this table). Meant to be called on every sync."""
        with self.conn:
            for abbreviation, full_name in web_providers.items():
                self.c.execute("INSERT OR IGNORE INTO source_web_provider_enum (abbreviation, full_name) VALUES (?, ?)", (abbreviation, full_name))

    def checkWebProvidersKnown(self, mediaDict):
        """Raises LocalLibraryError listing every web provider abbreviation referenced by
        mediaDict's local sources that isn't (yet) in source_web_provider_enum. Meant to be called
        right after the local scan and syncWebProvidersFromConfig, before any online scraping --
        this only depends on locally-scraped source strings, so there's no reason to only discover
        a config.ini gap at DB-write time, after a full sync's worth of scraping already ran."""
        usedAbbreviations = set()
        for medium in mediaDict.values():
            for mediaVersion in medium.mediaVersions:
                for source in mediaVersion.sources:
                    if source.web_provider is not None:
                        usedAbbreviations.add(source.web_provider)
        with self.conn:
            self.c.execute("SELECT abbreviation FROM source_web_provider_enum")
            knownAbbreviations = {row[0] for row in self.c.fetchall()}
        missing = usedAbbreviations - knownAbbreviations
        if missing:
            raise LocalLibraryError("unknown web provider abbreviation(s) " + ", ".join(sorted(missing)) +
                                     " -- add them to config.ini's [web_providers] section and sync again")

    def syncIgnoredAndWontaddIDs(self, ignored_ids, wontadd_ids):
        """Non-additively syncs ignored_ids/wontadd_ids from the given sets of imdb ids (see
        config.IGNORED_IDS_PATH/WONTADD_IDS_PATH) -- unlike syncWebProvidersFromConfig, removing
        an id from the source list actually removes it here, since these lists are meant to be
        fully user-editable. Meant to be called on every sync, before enforceIgnoredAndWontaddIDs."""
        with self.conn:
            self.c.execute("DELETE FROM ignored_ids")
            self.c.executemany("INSERT INTO ignored_ids VALUES (?)", [(imdb_id,) for imdb_id in ignored_ids])
            self.c.execute("DELETE FROM wontadd_ids")
            self.c.executemany("INSERT INTO wontadd_ids VALUES (?)", [(imdb_id,) for imdb_id in wontadd_ids])

    def enforceIgnoredAndWontaddIDs(self):
        """Enforces ignored_ids/wontadd_ids against the current DB state: raises LocalLibraryError
        if any locally-owned medium's id is on ignored_ids (this list is about whether a title
        deserves to exist in the DB at all -- never allowed to be locally owned, regardless of
        type), or on wontadd_ids while not being a series (wontadd_ids is about local-ownership
        effort, not worthiness of existing in the DB -- honoring a title's existence but declining
        to chase it down locally; for a series specifically this only ever means "no more episodes
        of this series are planned to be added", not a blanket ban -- an already- or newly-owned
        episode is fine, and the rest still get cataloged as referenced-only stubs like any other
        partially-owned series, same as if the series weren't on the list at all; wontadd here only
        keeps such a series' still-unowned episodes out of any to-be-added list generated from the
        DB). Also removes any referenced-only medium whose id is on ignored_ids -- fully, regardless
        of what still references it, unlike removeSingleMedium's "light-remove" (which exists for
        media that merely stopped being locally owned, not for media that must never be in the DB
        at all). Meant to be called right after syncIgnoredAndWontaddIDs, at the very start of every
        sync (before any local scanning/scraping) -- this reconciles drift left over from a list
        edited since the last sync. New violations introduced during the rest of the sync itself are
        instead caught on the go: newly-added local media are checked right after the local scan,
        and newly-discovered referenced ids on ignored_ids are simply never added in the first place,
        so nothing new for this method to clean up accumulates by the end."""
        with self.conn:
            self.c.execute("""SELECT m.imdb_id, m.original_title FROM media m
                JOIN title_type_enum tt ON m.title_type_id = tt.title_type_id
                WHERE m.subdir IS NOT NULL
                AND (
                    m.imdb_id IN (SELECT imdb_id FROM ignored_ids)
                    OR (m.imdb_id IN (SELECT imdb_id FROM wontadd_ids)
                        AND tt.title_type_name NOT IN (""" + ",".join("?" for _ in Media.seriesTitleTypes) + """))
                )""", tuple(Media.seriesTitleTypes))
            violatingLocal = self.c.fetchall()
        if violatingLocal:
            raise LocalLibraryError("locally-owned media found on the ignored/wontadd list(s): " +
                                     ", ".join(row[1] + " (tt" + str(row[0]).zfill(7) + ")" for row in violatingLocal))

        with self.conn:
            self.c.execute("""SELECT imdb_id, original_title, series_imdb_id FROM media WHERE subdir IS NULL
                AND imdb_id IN (SELECT imdb_id FROM ignored_ids)""")
            referencedIgnored = self.c.fetchall()
            for imdb_id, original_title, series_imdb_id in referencedIgnored:
                printDetail("Removing referenced medium " + original_title + " from DB (now on ignored list)")
                self.c.execute("SELECT imdb_interest_id FROM media_interests WHERE imdb_id=?", (imdb_id,))
                affectedInterestIDs = [row[0] for row in self.c.fetchall()]
                self.c.execute("SELECT person_id FROM credits WHERE imdb_id=?", (imdb_id,))
                affectedPersonIDs = [row[0] for row in self.c.fetchall()]

                # an ignored series must go regardless of any episode still needing it -- unlike
                # normal removal, "ignored" means gone no matter what, so its episodes are forced
                # out too (no-op if imdb_id isn't a series)
                self.c.execute("SELECT imdb_id FROM media WHERE series_imdb_id=?", (imdb_id,))
                for (episode_id,) in self.c.fetchall():
                    # only the incoming (foreign_imdb_id) side needs a manual delete -- it's ON
                    # DELETE RESTRICT, unlike the outgoing (imdb_id) side, which cascades from the
                    # DELETE FROM media right below
                    self.c.execute("DELETE FROM media_connections WHERE foreign_imdb_id=?", (episode_id,))
                    self.c.execute("DELETE FROM media WHERE imdb_id=?", (episode_id,))

                self.c.execute("DELETE FROM media_connections WHERE foreign_imdb_id=?", (imdb_id,)) # see comment above
                self.c.execute("DELETE FROM media WHERE imdb_id=?", (imdb_id,))
                self.__pruneOrphanedInterests(affectedInterestIDs)
                self.__pruneOrphanedPeople(affectedPersonIDs)

                # if imdb_id was itself an episode, its parent series might now be orphaned
                if series_imdb_id is not None:
                    self._pruneIfOrphanedNoCommit(series_imdb_id)

    def __pruneOrphanedInterests(self, imdb_interest_ids):
        """Removes any of the given interests (genre or subgenre) from interest_enum once they're
        no longer attached to any medium (media_interests) AND no longer have any subgenre
        depending on them as a parent. The second condition is always true for subgenres (nothing
        is ever a subgenre's child in this two-level taxonomy), so it only meaningfully restricts
        genres: a genre survives as long as it's either directly used, or still has a live
        subgenre under it. When a subgenre is pruned, its parent genre is re-checked too, since
        losing that subgenre may make the parent newly eligible."""
        idsToCheck = list(imdb_interest_ids)
        while idsToCheck:
            imdb_interest_id = idsToCheck.pop()

            self.c.execute("SELECT parent_imdb_interest_id FROM interest_enum WHERE imdb_interest_id = ?", (imdb_interest_id,))
            row = self.c.fetchone()
            if row is None:
                continue # already pruned (e.g. via an earlier id in this same batch), or never existed
            parent_id = row[0]

            self.c.execute("""
                DELETE FROM interest_enum
                WHERE imdb_interest_id = ?
                AND NOT EXISTS (SELECT 1 FROM media_interests WHERE imdb_interest_id = ?)
                AND NOT EXISTS (SELECT 1 FROM interest_enum WHERE parent_imdb_interest_id = ?)
            """, (imdb_interest_id, imdb_interest_id, imdb_interest_id))

            if self.c.rowcount > 0 and parent_id is not None:
                idsToCheck.append(parent_id)

    def __pruneOrphanedPeople(self, person_ids):
        """Removes any of the given people from people once no credits row references them anymore
        -- the credits/people analogue of __pruneOrphanedInterests. Languages/countries no longer
        need an equivalent: iso_language_enum/iso_country_enum are fixed reference tables, see
        DBControl.createMediaDB."""
        for person_id in person_ids:
            self.c.execute("""
                DELETE FROM people
                WHERE imdb_id = ?
                AND NOT EXISTS (SELECT 1 FROM credits WHERE person_id = ?)
            """, (person_id, person_id))

    def __removeUnneededSeriesEpisodes(self, series_imdb_id):
        """Removes every episode of the given series that's neither locally owned nor referenced by
        anything else (media_connections). Returns True if none remain afterward -- i.e. the series
        itself has no more reason to exist because of its episodes -- or False if at least one is
        still needed, in which case the series must survive too (series_imdb_id's FK requires the
        series row to exist as long as any episode points at it). A no-op, returning True, for a
        medium that isn't a series (nothing ever has series_imdb_id pointing at a movie/episode)."""
        self.c.execute("SELECT imdb_id, original_title, subdir FROM media WHERE series_imdb_id=?", (series_imdb_id,))
        episodes = self.c.fetchall()
        anyStillNeeded = False
        for episode_id, episode_title, episode_subdir in episodes:
            if episode_subdir is not None:
                anyStillNeeded = True
                continue
            self.c.execute("SELECT * FROM media_connections WHERE foreign_imdb_id=?", (episode_id,))
            if len(self.c.fetchall()) != 0:
                anyStillNeeded = True
                continue
            printDetail("Removing episode " + str(episode_title) + " from DB (no longer needed)")
            # only the incoming (foreign_imdb_id) side needs a manual delete -- it's ON DELETE
            # RESTRICT, unlike the outgoing (imdb_id) side, which cascades from the DELETE FROM
            # media right below
            self.c.execute("DELETE FROM media_connections WHERE foreign_imdb_id=?", (episode_id,))
            self.c.execute("DELETE FROM media WHERE imdb_id=?", (episode_id,))
        return not anyStillNeeded

    def _pruneIfOrphanedNoCommit(self, imdb_id):
        """Removes imdb_id's media row if it's a referenced-only title (subdir IS NULL) that's no
        longer referenced by anything (no remaining media_connections pointing at it) -- and, if
        it's a series, only once every one of its episodes is independently removable too (via
        __removeUnneededSeriesEpisodes: a series can't be safely deleted while it still has an
        episode that's owned or referenced, since series_imdb_id's FK requires the series row to
        exist as long as any episode points at it -- checked explicitly here rather than relying on
        that FK to reject an unsafe delete, since a referenced-only series can and does have its own
        referenced-only episodes in practice). A no-op if imdb_id doesn't exist, is locally owned,
        is still referenced, or (for a series) still has a needed episode.

        No transaction of its own -- only call this from inside an already-open "with self.conn:"/
        "with db.transaction():" block, same convention as _addMultipleMediaNoCommit. Shared by
        every caller that might have just removed the last thing keeping some other medium around
        (removeSingleMedium's own outgoing connections and its removed episode's parent series,
        removeVanishedEpisode's parent series, enforceIgnoredAndWontaddIDs' parent series).

        If imdb_id itself turns out to be an episode, removing it recurses into its own parent
        series -- without this, a caller that doesn't already know imdb_id's series_imdb_id ahead of
        time (e.g. pruning a former outgoing connection target, which could be anything) would leave
        that series behind as a dangling stub with no episodes once its last one is pruned here."""
        self.c.execute("""SELECT m.subdir, m.original_title, tt.title_type_name, m.series_imdb_id FROM media m
            JOIN title_type_enum tt ON tt.title_type_id = m.title_type_id
            WHERE m.imdb_id=?""", (imdb_id,))
        row = self.c.fetchone()
        if row is None or row[0] is not None:
            return # doesn't exist, already removed, or still locally owned
        _, original_title, title_type_name, series_imdb_id = row

        self.c.execute("SELECT * FROM media_connections WHERE foreign_imdb_id=?", (imdb_id,))
        if len(self.c.fetchall()) != 0:
            return # still referenced by something else

        if title_type_name in Media.seriesTitleTypes and not self.__removeUnneededSeriesEpisodes(imdb_id):
            return # still has a needed episode

        printDetail("Removing referenced medium " + str(original_title) + " from DB (no longer needed)")
        # only the incoming (foreign_imdb_id) side needs a manual delete -- it's ON DELETE
        # RESTRICT, unlike the outgoing (imdb_id) side, which cascades from the DELETE FROM
        # media right below
        self.c.execute("DELETE FROM media_connections WHERE foreign_imdb_id=?", (imdb_id,))
        self.c.execute("DELETE FROM media WHERE imdb_id=?", (imdb_id,))
        if series_imdb_id is not None:
            self._pruneIfOrphanedNoCommit(series_imdb_id)

    def __getTitleTypeIDByTitleTypeName(self, title_type_name):
        # no transaction of its own -- called from within other methods' own "with self.conn:"
        # (addSingleMediumWoConnections, refreshTitleBasics), which a nested one here would
        # prematurely commit (Python's sqlite3 context manager doesn't nest)
        self.c.execute("SELECT title_type_id FROM title_type_enum WHERE title_type_name=?", (title_type_name,))
        title_type_id = self.c.fetchone()
        if not title_type_id or not title_type_id[0]:
            raise RuntimeError('unknown titleType ' + title_type_name)
        return(title_type_id[0])

    def __getTitleTypeNameByTitleTypeID(self, title_type_id):
        with self.conn:
            self.c.execute("SELECT title_type_name FROM title_type_enum WHERE title_type_id=?", (title_type_id,))
            title_type_name = self.c.fetchone()
            if not title_type_name or not title_type_name[0]:
                raise RuntimeError('unknown titleType ID ' + str(title_type_id))
            return(title_type_name[0])

    def __getConnectionTypeIDByConnectionTypeName(self, connectionType_name):
        # no transaction of its own -- see __getTitleTypeIDByTitleTypeName
        self.c.execute("SELECT connection_type_id FROM connection_type_enum WHERE connection_type_name=?", (connectionType_name,))
        connection_type_id = self.c.fetchone()
        if not connection_type_id or not connection_type_id[0]:
            raise RuntimeError('unknown connection type ' + connectionType_name)
        return(connection_type_id[0])

    def __getConnectionTypeNameByConnectionTypeID(self, connectionType_id):
        with self.conn:
            self.c.execute("SELECT connection_type_name FROM connection_type_enum WHERE connection_type_id=?", (connectionType_id,))
            connection_type_name = self.c.fetchone()
            if not connection_type_name or not connection_type_name[0]:
                raise RuntimeError('unknown connection type ' + str(connectionType_id))
            return(connection_type_name[0])

    def __getCreditRoleIDByCreditRoleName(self, credit_role_name):
        # credit_role_name always comes from Credit.creditRoleList, which is what seeds this enum,
        # so a miss here means the two have drifted -- an internal bug, not bad local data.
        # No transaction of its own -- see __getTitleTypeIDByTitleTypeName.
        self.c.execute("SELECT credit_role_id FROM credit_role_enum WHERE credit_role_name=?", (credit_role_name,))
        credit_role_id = self.c.fetchone()
        if not credit_role_id:
            raise RuntimeError('unknown credit role ' + credit_role_name)
        return(credit_role_id[0])

    def __getSourceTypeIDByName(self, source_type_name):
        # source_type_name always comes from Media.sourceTypeList, which is what seeds this
        # enum, so a miss here means the two have drifted -- an internal bug, not bad local data.
        # No transaction of its own -- see __getTitleTypeIDByTitleTypeName.
        self.c.execute("SELECT source_type_id FROM source_type_enum WHERE source_type_name=?", (source_type_name,))
        source_type_id = self.c.fetchone()
        if not source_type_id:
            raise RuntimeError('unknown source type ' + source_type_name)
        return(source_type_id[0])

    def __getSourceRoleIDByName(self, role_name):
        # role_name always comes from Media.sourceRoleList, which is what seeds this enum, so
        # a miss here means the two have drifted -- an internal bug, not bad local data.
        # No transaction of its own -- see __getTitleTypeIDByTitleTypeName.
        self.c.execute("SELECT role_id FROM source_role_enum WHERE role_name=?", (role_name,))
        role_id = self.c.fetchone()
        if not role_id:
            raise RuntimeError('unknown source role ' + role_name)
        return(role_id[0])

    def __getWebProviderIDByAbbreviation(self, abbreviation):
        # unlike the two lookups above, a miss here is a genuine local-data problem: the source
        # string references a web provider abbreviation not present in source_web_provider_enum
        # (and therefore not in config.ini's [web_providers] section either, at least not as of
        # the last sync -- see DBControl.syncWebProvidersFromConfig). No transaction of its own --
        # see __getTitleTypeIDByTitleTypeName.
        self.c.execute("SELECT web_provider_id FROM source_web_provider_enum WHERE abbreviation=?", (abbreviation,))
        web_provider_id = self.c.fetchone()
        if not web_provider_id:
            raise LocalLibraryError("unknown web provider abbreviation '" + abbreviation + "' -- add it to config.ini's [web_providers] section and sync again")
        return(web_provider_id[0])

    def determineNewlyAddedMedia(self, mediaDict):
        newlyAddedDict = {}
        with self.conn:
            for medium in mediaDict.values():
                self.c.execute("SELECT original_title, subdir FROM media WHERE imdb_id = ?", (medium.imdb_id,)) # need to get original_title as well, as otherwise no NULL subdirs will be returned
                data = self.c.fetchall()
                if len(data) == 0 or data[0][1] == None:
                    newlyAddedDict[medium.imdb_id] = medium
        return newlyAddedDict

    def determineLocallyRemovedMedia(self, mediaDict):
        removedDict = {}
        with self.conn:
            self.c.execute("SELECT imdb_id, original_title, series_imdb_id FROM media WHERE media.subdir IS NOT NULL")
            data = self.c.fetchall()
            for db_medium in data:
                if db_medium[0] not in mediaDict:
                    removedMedium = Media(None, None, db_medium[0])
                    removedMedium.original_title = db_medium[1]
                    removedMedium.series_imdb_id = db_medium[2]
                    removedDict[removedMedium.imdb_id] = removedMedium
        return removedDict

    def determineMediaNeedingUpdate(self, mediaDict, checkMtimeHeuristic):
        """Compares mediaDict's freshly-scanned mediaVersions against what's currently stored -- any
        medium whose set of version filenames no longer matches what's on record (a file renamed, a
        version added, a version removed while another survives -- anything that changes WHICH files
        exist, not just their content) is returned, so the caller can remove and re-add it (see
        config.ini's [media_update]). This part is unconditional, regardless of checkMtimeHeuristic --
        a renamed/added/removed file is a plain fact about what's on disk, not a guess, so there's no
        reason to make it opt-in.

        If checkMtimeHeuristic is also true, a medium whose files match the same set but has at
        least one mediaVersion with a newer mtime than what's on record is included too (the
        original, narrower case this started as: an unchanged filename whose content was replaced in
        place, e.g. a remux/remaster overwriting the same path). This part IS opt-in (see
        config.MEDIA_AUTO_UPDATE_ENABLED, gated at the main.py call site) -- unlike a changed
        filename set, an mtime bump is a heuristic, not a guarantee: a copy/restore could bump it
        without real content changing.

        A medium with no existing media_versions rows at all doesn't count either way -- that's an
        ordinary newly-added title, not an update.

        Also includes a series itself once every one of its currently-known episodes ends up in the
        result: episodes are the only things ever flagged directly (a series has no mediaVersions of
        its own), so without this a series updated across its whole season would otherwise survive
        the run untouched -- still locally owned, but with zero episodes left recorded -- and stay
        committed in exactly that inconsistent state if the sync aborted before those episodes were
        re-added (removals commit immediately, independent of the rest of the sync). Including the
        series here instead means an abort leaves it in the same, already-safe "not locally owned"
        state as a genuine removal. No particular ordering is needed in the returned dict for this to
        resolve correctly -- removeSingleMedium re-checks each episode's series via
        _pruneIfOrphanedNoCommit as it goes, so the series converges to fully removed by the end of
        the batch regardless of whether it's processed before or after its episodes."""
        with self.conn:
            self.c.execute("SELECT imdb_id, filename, mtime FROM media_versions")
            storedVersionsByID = {}
            for imdb_id, filename, mtime in self.c.fetchall():
                storedVersionsByID.setdefault(imdb_id, {})[filename] = mtime

        updatedDict = {}
        for medium in mediaDict.values():
            storedVersions = storedVersionsByID.get(medium.imdb_id)
            if storedVersions is None:
                continue # no existing media_versions rows at all -- newly-added, not an update

            freshFilenames = {mediaVersion.filename for mediaVersion in medium.mediaVersions}
            if freshFilenames != set(storedVersions):
                # the set of files itself changed -- a rename, an added version, or a removed one
                # (while at least one other survives; losing every version entirely instead means
                # this medium wasn't found by the local scan at all, so it's not in mediaDict to
                # begin with -- that's determineLocallyRemovedMedia's case, not this one)
                updatedDict[medium.imdb_id] = medium
                continue

            if not checkMtimeHeuristic:
                continue

            for mediaVersion in medium.mediaVersions:
                if mediaVersion.mtime is None:
                    continue
                storedMtime = storedVersions[mediaVersion.filename]
                if storedMtime is not None and mediaVersion.mtime > storedMtime:
                    updatedDict[medium.imdb_id] = medium
                    break

        affectedSeriesIDs = {m.series_imdb_id for m in updatedDict.values() if m.series_imdb_id is not None}
        with self.conn:
            for series_imdb_id in affectedSeriesIDs:
                self.c.execute("SELECT imdb_id FROM media WHERE series_imdb_id=?", (series_imdb_id,))
                episodeIDs = [row[0] for row in self.c.fetchall()]
                if not all(episode_id in updatedDict for episode_id in episodeIDs):
                    continue # at least one episode isn't part of this update -- series still needed
                self.c.execute("SELECT subdir, original_title FROM media WHERE imdb_id=?", (series_imdb_id,))
                seriesRow = self.c.fetchone()
                if seriesRow is None or seriesRow[0] is None:
                    continue # already not locally owned -- nothing to do
                seriesStub = Media(None, None, series_imdb_id)
                seriesStub.original_title = seriesRow[1]
                updatedDict[series_imdb_id] = seriesStub
        return updatedDict

    def getReferencedOnlyMedia(self):
        """Referenced-only media (subdir IS NULL) that's actually still a to-be-added candidate --
        excludes anything on wontadd_ids itself (its own id directly listed), and also excludes a
        referenced-only episode whose PARENT series is on wontadd_ids: per
        DBControl.enforceIgnoredAndWontaddIDs's docstring, wontadd_ids on a series means no more of
        its episodes are being pursued, so an unowned one is exactly as not-to-be-added as if it
        were listed directly."""
        with self.conn:
            self.c.execute("""SELECT original_title, start_year, rating_mul10, num_votes FROM media
                WHERE subdir IS NULL
                AND imdb_id NOT IN (SELECT imdb_id FROM wontadd_ids)
                AND (series_imdb_id IS NULL OR series_imdb_id NOT IN (SELECT imdb_id FROM wontadd_ids))
                ORDER BY num_votes DESC""")
            return(self.c.fetchall())

    def __getMovieObjectFromDBRow(self, dbRow):
        # imdb_id, title_type_id, original_title, primary_title, start_year, end_year, rating_mul10, num_votes, release_month, release_day, subdir, plot_summary, season_number, episode_number, series_imdb_id, intended_order
        mediaObject = Media(None, None, dbRow[0])
        mediaObject.original_title = dbRow[2]
        mediaObject.primary_title = dbRow[3]
        mediaObject.start_year = dbRow[4]
        mediaObject.end_year = dbRow[5]
        mediaObject.rating_mul10 = dbRow[6]
        mediaObject.num_votes = dbRow[7]
        mediaObject.release_month = dbRow[8]
        mediaObject.release_day = dbRow[9]
        mediaObject.subdir = dbRow[10]
        mediaObject.plot_summary = dbRow[11]
        mediaObject.season_number = dbRow[12]
        mediaObject.episode_number = dbRow[13]
        mediaObject.series_imdb_id = dbRow[14]
        mediaObject.intended_order = dbRow[15]
        mediaObject.titleType = self.__getTitleTypeNameByTitleTypeID(dbRow[1])
        mediaObject.interests = self.__getInterestIDList(dbRow[0])
        mediaObject.languages = self.__getOrderedCodeList("media_languages", "language_code", dbRow[0])
        mediaObject.countries = self.__getOrderedCodeList("media_countries", "country_code", dbRow[0])
        mediaObject.mediaVersions = self.__getMediaVersionList(dbRow[0])
        mediaObject.mediaConnections = self.__getMediaConnectionsList(dbRow[0])
        return mediaObject

    def __getInterestIDList(self, imdbID):
        with self.conn:
            self.c.execute("SELECT imdb_interest_id FROM media_interests WHERE imdb_id=?", (imdbID,))
            return [row[0] for row in self.c.fetchall()]

    def __getOrderedCodeList(self, table, codeColumn, imdbID):
        with self.conn:
            self.c.execute("SELECT " + codeColumn + " FROM " + table + " WHERE imdb_id=? ORDER BY ordering", (imdbID,))
            return [row[0] for row in self.c.fetchall()]

    def __getMediaVersionList(self, imdbID):
        with self.conn:
            self.c.execute("SELECT * FROM media_versions WHERE imdb_id=?", (imdbID,))
            dbResult = self.c.fetchall()
            resultList = []
            for mediaVersionRow in dbResult:
                resultList.append(MediaVersion(mediaVersionRow[1], mediaVersionRow[2], mediaVersionRow[3]))
            return resultList

    def __getMediaConnectionsList(self, imdbID):
        with self.conn:
            self.c.execute("SELECT * FROM media_connections WHERE imdb_id=?", (imdbID,))
            dbResult = self.c.fetchall()
            resultList = []
            for mediaConnectionRow in dbResult:
                resultList.append(MediaConnection(mediaConnectionRow[1], self.__getConnectionTypeNameByConnectionTypeID(mediaConnectionRow[2])))
            return resultList

    def getAllMovieObjects(self):
        resultDict = {}
        with self.conn:
            self.c.execute("SELECT * FROM media")
            dbResult = self.c.fetchall()
            for dbRow in dbResult:
                resultDict[dbRow[0]] = self.__getMovieObjectFromDBRow(dbRow)
        return resultDict
