# Zdjęcia syntetycznego zestawu wydarzeń

Zdjęcia pochodzą z Wikimedia Commons, z wyjątkiem siedmiu plików wygenerowanych przez AI (niżej), i służą wyłącznie testom oraz ręcznemu przeglądowi.
Dobór i zakres użycia opisuje reguła
[zasobów z zewnętrznych źródeł](https://github.com/Adinas92/event-map-docs/blob/main/docs/standards/bezpieczenstwo-danych-i-sekretow.md#zasoby-z-zewnętrznych-źródeł)
w standardzie danych Event Map. Zestaw jest dopuszczony tylko na LOCAL i DEV. Na TEST i PROD
trafia dopiero po zatwierdzeniu przez prawnika (zob. analizy prawne w wiki) albo po wymianie na własne zdjęcia.

Pliki `offer-*.jpg` ilustrują fikcyjne oferty reklamowe zestawu: zdjęcia z Wikimedia Commons bez
rozpoznawalnych osób. Widoczne na nich marki produktów i napisy (np. nazwa producenta tarczy na
`offer-pub.jpg`, okładki książek na `offer-bookshop.jpg`) nie należą do fikcyjnych ofert. `offer-pub.jpg`
(jedna tarcza) i `offer-sport-shop.jpg` (piłka bez etykiety) są wykadrowane do kwadratu i zapisane
w 640 × 640 px. Na `offer-cafe.jpg` widać w tle dwie osoby z daleka i nieostro, bez możliwości identyfikacji.

Siedem plików wygenerowano przez AI i podmieniono pod dotychczasowymi nazwami: `jazz-indoor.jpg`,
`food-market.jpg`, `standup.jpg`, `puppet-theatre.jpg`, `kayak.jpg`, `exhibition.jpg` i `ceramics.jpg`.
Ich wpis w tabeli ma w kolumnie autora napis „wygenerowane przez AI” z dostawcą, modelem i datą,
a w kolumnach licencji i źródła „brak”, bo nie ma oryginału ani licencji zewnętrznej. Pliki zachowują
znacznik XMP `DigitalSourceType = trainedAlgorithmicMedia`, a seed ustawia dla nich pochodzenie
`AI_GENERATED`, więc UI pokazuje etykietę „Wygenerowane przez AI”. Obejrzano je według reguł 1–4
zasobów z zewnętrznych źródeł (osoby, symbole, marki): na zdjęciach są wyłącznie postacie wygenerowane
(nie realne osoby), widoczne z dalszego planu, od tyłu lub nieostro, bez flag, symboli i logo marek. Zestaw jest nadal
dopuszczony tylko na LOCAL i DEV; użycie zdjęć AI na TEST i PROD wymaga oceny prawnika.

Pozostałe pliki to kopia oryginału zmniejszona do 640 px szerokości i zapisana ponownie jako JPEG
(zmiana wprowadzona przez autorów zestawu). Licencje: CC0, public domain, CC BY, CC BY-SA. Tabela podaje
autora, tytuł, link do źródła i link do licencji. Dla domeny publicznej kolumna licencji podaje podstawę
statusu (szablon Commons), a link prowadzi do jego opisu. Zdjęcia z CC BY-SA zachowują tę licencję.
Zdjęcia z zasobów rządu USA nie oznaczają poparcia żadnej instytucji.

Na kilku zdjęciach widać uczestników wydarzeń z daleka lub od tyłu. Ocena według reguły z 2026-11-30
(podgląd i metadane): `jazz-outdoor.jpg` ma w tytule źródła nazwę zespołu, ale zespołu nie widać
na zdjęciu; `off-road.jpg` (US Army) i `cinema.jpg` (U.S. Embassy) mają autora instytucjonalnego,
a podgląd nie pokazuje flag ani symboli; `volleyball.jpg` to ujęcie hali z daleka, bez rozpoznawalnych
osób i czytelnych symboli. Pozostałe pliki wymagają takiego przeglądu przed użyciem zestawu na DEV.

Dwadzieścia plików dodanych 2026-12-02 dla rodzajów bloku miesięcznego (ostatnie 20 wierszy
tabeli, od `ceramics.jpg` do `first-aid.jpg`) obejrzano według tej samej reguły przed dodaniem:
bez osób rozpoznawalnych (pojedyncze sylwetki z daleka, od tyłu albo nieostre), bez flag,
symboli i wyraźnych logo marek. `photo-walk.jpg` i `cycling.jpg` mają mały podpis autora
zdjęcia w rogu, a `fitness-workout.jpg` napis „Fitness” na stopniu do ćwiczeń.

| Plik | Tytuł na Commons | Autor | Licencja | Link do licencji | Strona źródłowa |
| --- | --- | --- | --- | --- | --- |
| board-games.jpg | Azul board game.jpg | Gepsimos | CC0 | http://creativecommons.org/publicdomain/zero/1.0/deed.en | https://commons.wikimedia.org/wiki/File:Azul_board_game.jpg |
| cinema.jpg | Brunei Film Blitz opens with screening of U.S. Small Grants Project “Mengupas Cerita” 02.jpg | U.S. Embassy in Brunei Darussalam | Public domain (PD-USGov-DOS) | https://commons.wikimedia.org/wiki/Template:PD-USGov-DOS | https://commons.wikimedia.org/wiki/File:Brunei_Film_Blitz_opens_with_screening_of_U.S._Small_Grants_Project_%E2%80%9CMengupas_Cerita%E2%80%9D_02.jpg |
| city-walk.jpg | 2018-07-08 Old Town Market Square in Warsaw.jpg | Maksym Kozlenko | CC BY-SA 4.0 | https://creativecommons.org/licenses/by-sa/4.0 | https://commons.wikimedia.org/wiki/File:2018-07-08_Old_Town_Market_Square_in_Warsaw.jpg |
| classic-cars.jpg | 2022 Downtown West Allis Classic Car Show 013 (1970 Plymouth Barracuda).jpg | Michael Barera | CC BY-SA 4.0 | https://creativecommons.org/licenses/by-sa/4.0 | https://commons.wikimedia.org/wiki/File:2022_Downtown_West_Allis_Classic_Car_Show_013_(1970_Plymouth_Barracuda).jpg |
| classical-concert.jpg | Casals Forum, reading and string quartet Kreutzer-Sonate.jpg | Gerda Arendt | CC0 | http://creativecommons.org/publicdomain/zero/1.0/deed.en | https://commons.wikimedia.org/wiki/File:Casals_Forum,_reading_and_string_quartet_Kreutzer-Sonate.jpg |
| club-night.jpg | Bob Beaman Nightclub - DJ Booth.jpg | Arnold Jaeger Werner | CC BY 2.0 | https://creativecommons.org/licenses/by/2.0 | https://commons.wikimedia.org/wiki/File:Bob_Beaman_Nightclub_-_DJ_Booth.jpg |
| dance.jpg | Corporate Balloon Drop over Dance Floor.jpg | YTE Events and Balloon Decor | CC BY-SA 4.0 | https://creativecommons.org/licenses/by-sa/4.0 | https://commons.wikimedia.org/wiki/File:Corporate_Balloon_Drop_over_Dance_Floor.jpg |
| flea-market.jpg | Flea Market in Pensacola, Florida, 2020.jpg | Carol M. Highsmith | Public domain (PD-Highsmith) | https://commons.wikimedia.org/wiki/Template:PD-Highsmith | https://commons.wikimedia.org/wiki/File:Flea_Market_in_Pensacola,_Florida,_2020.jpg |
| food-market.jpg | Wieczorny targ z food truckami, lampiony i girlandy światełek | wygenerowane przez AI: OpenAI, model gpt-image-2, 2026-12-21 | wynik generowania, bez licencji zewnętrznej; prawa według warunków dostawcy, do oceny prawnika przed TEST i PROD | brak (nie dotyczy) | brak (nie dotyczy) |
| games-tech.jpg | Gaming PC-Setup - Astaroth- The Completed System.jpg | Brian Wong | CC BY-SA 2.0 | https://creativecommons.org/licenses/by-sa/2.0 | https://commons.wikimedia.org/wiki/File:Gaming_PC-Setup_-_Astaroth-_The_Completed_System.jpg |
| jazz-indoor.jpg | Saksofonista i zespół jazzowy w zadymionym klubie, ciepłe światło | wygenerowane przez AI: OpenAI, model gpt-image-2, 2026-12-21 | wynik generowania, bez licencji zewnętrznej; prawa według warunków dostawcy, do oceny prawnika przed TEST i PROD | brak (nie dotyczy) | brak (nie dotyczy) |
| jazz-outdoor.jpg | McFly @ Scarborough Open Air Theatre 2025, Post-Twin Atlantic Stage.jpg | Hullian111 | CC BY-SA 4.0 | https://creativecommons.org/licenses/by-sa/4.0 | https://commons.wikimedia.org/wiki/File:McFly_@_Scarborough_Open_Air_Theatre_2025,_Post-Twin_Atlantic_Stage.jpg |
| kids-workshop.jpg | Board game pieces.jpg | Mshuang2 | CC0 | http://creativecommons.org/publicdomain/zero/1.0/deed.en | https://commons.wikimedia.org/wiki/File:Board_game_pieces.jpg |
| lecture.jpg | Curtis Lecture Halls interior view3 empty class.jpg | Theonlysilentbob | CC BY-SA 3.0 | http://creativecommons.org/licenses/by-sa/3.0/ | https://commons.wikimedia.org/wiki/File:Curtis_Lecture_Halls_interior_view3_empty_class.jpg |
| off-road.jpg | Off the grid, MWR hosts first trail adventure for off-road enthusiasts 140831-A-KH320-398.jpg | Spc. Nadine White | Public domain (PD-USGov-Military-Army) | https://commons.wikimedia.org/wiki/Template:PD-USGov-Military-Army | https://commons.wikimedia.org/wiki/File:Off_the_grid,_MWR_hosts_first_trail_adventure_for_off-road_enthusiasts_140831-A-KH320-398.jpg |
| painting.jpg | Gallery of Polish Painting and European Decorative Arts, National Museum in Kielce, czerwiec 2025, SOULinPIX 092.jpg | Krzysztof Popławski | CC BY 4.0 | https://creativecommons.org/licenses/by/4.0 | https://commons.wikimedia.org/wiki/File:Gallery_of_Polish_Painting_and_European_Decorative_Arts,_National_Museum_in_Kielce,_czerwiec_2025,_SOULinPIX_092.jpg |
| picnic.jpg | Picnic basket (Unsplash).jpg | Bonnie Kittle bonniekdesign | CC0 | http://creativecommons.org/publicdomain/zero/1.0/deed.en | https://commons.wikimedia.org/wiki/File:Picnic_basket_(Unsplash).jpg |
| rock-concert.jpg | D (258783535).jpeg | Weston Woodbury | CC BY 3.0 | https://creativecommons.org/licenses/by/3.0 | https://commons.wikimedia.org/wiki/File:D_(258783535).jpeg |
| running.jpg | Billdalsparken parkrun Goteborg Sweden 6June2023.jpg | R. Henrik Nilsson | CC BY-SA 4.0 | https://creativecommons.org/licenses/by-sa/4.0 | https://commons.wikimedia.org/wiki/File:Billdalsparken_parkrun_Goteborg_Sweden_6June2023.jpg |
| standup.jpg | Pusta scena stand-upu: mikrofon i stołek przed ceglaną ścianą | wygenerowane przez AI: OpenAI, model gpt-image-2, 2026-12-21 | wynik generowania, bez licencji zewnętrznej; prawa według warunków dostawcy, do oceny prawnika przed TEST i PROD | brak (nie dotyczy) | brak (nie dotyczy) |
| street-art.jpg | Street Art (Mural) 1, Plaza de España.jpg | Toatway | CC BY-SA 4.0 | https://creativecommons.org/licenses/by-sa/4.0 | https://commons.wikimedia.org/wiki/File:Street_Art_(Mural)_1,_Plaza_de_Espa%C3%B1a.jpg |
| theatre.jpg | Lyric Theatre Sydney - Wicked 2023 - front stage 2.jpg | Chris.sherlock2 | CC BY-SA 4.0 | https://creativecommons.org/licenses/by-sa/4.0 | https://commons.wikimedia.org/wiki/File:Lyric_Theatre_Sydney_-_Wicked_2023_-_front_stage_2.jpg |
| volleyball.jpg | Netherlands - Poland women's volleyball match 09.01.2020.jpg | Olos88 | CC0 | http://creativecommons.org/publicdomain/zero/1.0/deed.en | https://commons.wikimedia.org/wiki/File:Netherlands_-_Poland_women%27s_volleyball_match_09.01.2020.jpg |
| yoga.jpg | Group practicing yoga under the Arch (7f0514bb-aeba-d592-ee11-cc28f82d2896).jpg | NPS | Public domain (PD-USGov-NPS) | https://commons.wikimedia.org/wiki/Template:PD-USGov-NPS | https://commons.wikimedia.org/wiki/File:Group_practicing_yoga_under_the_Arch_(7f0514bb-aeba-d592-ee11-cc28f82d2896).jpg |
| ceramics.jpg | Ręce formujące naczynie na kole garncarskim, styl akwareli | wygenerowane przez AI: OpenAI, model gpt-image-2, 2026-12-21 | wynik generowania, bez licencji zewnętrznej; prawa według warunków dostawcy, do oceny prawnika przed TEST i PROD | brak (nie dotyczy) | brak (nie dotyczy) |
| cooking-class.jpg | Freshly chopped vegetables on a wooden cutting board.jpg | Shixart1985 | CC BY 2.0 | https://creativecommons.org/licenses/by/2.0 | https://commons.wikimedia.org/wiki/File:Freshly_chopped_vegetables_on_a_wooden_cutting_board.jpg |
| photo-walk.jpg | Photographer And City (25993755).jpeg | Engin Asil | CC BY-SA 3.0 | https://creativecommons.org/licenses/by-sa/3.0 | https://commons.wikimedia.org/wiki/File:Photographer_And_City_(25993755).jpeg |
| book-club.jpg | Library stacks of books and bookshelf.jpg | Shixart1985 | CC BY 2.0 | https://creativecommons.org/licenses/by/2.0 | https://commons.wikimedia.org/wiki/File:Library_stacks_of_books_and_bookshelf.jpg |
| exhibition.jpg | Galeria sztuki nowoczesnej, zwiedzający przed obrazami | wygenerowane przez AI: OpenAI, model gpt-image-2, 2026-12-21 | wynik generowania, bez licencji zewnętrznej; prawa według warunków dostawcy, do oceny prawnika przed TEST i PROD | brak (nie dotyczy) | brak (nie dotyczy) |
| opera.jpg | War Memorial Opera House auditorium upper levels.jpg | Andreas Praefcke | Public domain (PD-self) | https://commons.wikimedia.org/wiki/Template:PD-self | https://commons.wikimedia.org/wiki/File:War_Memorial_Opera_House_auditorium_upper_levels.jpg |
| organ-concert.jpg | Pipe Organ Hall of Chengdu City Concert Hall.jpg | MspreilsCN | CC0 | http://creativecommons.org/publicdomain/zero/1.0/deed.en | https://commons.wikimedia.org/wiki/File:Pipe_Organ_Hall_of_Chengdu_City_Concert_Hall.jpg |
| cycling.jpg | Bicycle Path in Liepāja City Park.jpg | ---=XEON=--- | CC BY 3.0 | https://creativecommons.org/licenses/by/3.0 | https://commons.wikimedia.org/wiki/File:Bicycle_Path_in_Liep%C4%81ja_City_Park.jpg |
| climbing.jpg | Climbing wall 20211103 145408.jpg | Ka23 13 | CC BY-SA 4.0 | https://creativecommons.org/licenses/by-sa/4.0 | https://commons.wikimedia.org/wiki/File:Climbing_wall_20211103_145408.jpg |
| chess.jpg | Chess board with pieces.jpg | Aaaatu | CC BY-SA 4.0 | https://creativecommons.org/licenses/by-sa/4.0 | https://commons.wikimedia.org/wiki/File:Chess_board_with_pieces.jpg |
| astronomy.jpg | AT4 under the night sky (eso-paranal-lv3).jpg | ESO | CC BY 4.0 | https://creativecommons.org/licenses/by/4.0 | https://commons.wikimedia.org/wiki/File:AT4_under_the_night_sky_(eso-paranal-lv3).jpg |
| kayak.jpg | Kajakarze na jeziorze w słoneczny dzień | wygenerowane przez AI: OpenAI, model gpt-image-2, 2026-12-21 | wynik generowania, bez licencji zewnętrznej; prawa według warunków dostawcy, do oceny prawnika przed TEST i PROD | brak (nie dotyczy) | brak (nie dotyczy) |
| football.jpg | DZ6 2354 Empty bleachers and a covered grandstand overlook a quiet artificial-turf sports field at dusk.jpg | PattayaPatrol | CC BY-SA 4.0 | https://creativecommons.org/licenses/by-sa/4.0 | https://commons.wikimedia.org/wiki/File:DZ6_2354_Empty_bleachers_and_a_covered_grandstand_overlook_a_quiet_artificial-turf_sports_field_at_dusk.jpg |
| tennis.jpg | An empty tennis court showcases an umpire chair positioned behind the net.jpg | Shixart1985 | CC BY 2.0 | https://creativecommons.org/licenses/by/2.0 | https://commons.wikimedia.org/wiki/File:An_empty_tennis_court_showcases_an_umpire_chair_positioned_behind_the_net.jpg |
| coffee-meetup.jpg | Coffee in Montreal (Unsplash).jpg | Luke Chesser lukechesser | CC0 | http://creativecommons.org/publicdomain/zero/1.0/deed.en | https://commons.wikimedia.org/wiki/File:Coffee_in_Montreal_(Unsplash).jpg |
| open-air-cinema.jpg | Drive-in (3439524162).jpg | Christopher Michel | CC BY 2.0 | https://creativecommons.org/licenses/by/2.0 | https://commons.wikimedia.org/wiki/File:Drive-in_(3439524162).jpg |
| puppet-theatre.jpg | Scena teatru lalek: dwie marionetki przed malowaną dekoracją | wygenerowane przez AI: OpenAI, model gpt-image-2, 2026-12-21 | wynik generowania, bez licencji zewnętrznej; prawa według warunków dostawcy, do oceny prawnika przed TEST i PROD | brak (nie dotyczy) | brak (nie dotyczy) |
| botanical-garden.jpg | RO Bucharest Botanical Garden new greenhouse 02.jpg | Whitepixels | CC0 | http://creativecommons.org/publicdomain/zero/1.0/deed.en | https://commons.wikimedia.org/wiki/File:RO_Bucharest_Botanical_Garden_new_greenhouse_02.jpg |
| fitness-workout.jpg | Kettlebell and dumbbell in front of a woman in the gym.jpg | Shixart1985 | CC BY 2.0 | https://creativecommons.org/licenses/by/2.0 | https://commons.wikimedia.org/wiki/File:Kettlebell_and_dumbbell_in_front_of_a_woman_in_the_gym.jpg |
| first-aid.jpg | Automated external defibrillator (AED) Automatyczny defibrylator zewnętrzny, Tomaszów Mazowiecki, Poland.jpg | WrS.tm.pl | CC0 | http://creativecommons.org/publicdomain/zero/1.0/deed.en | https://commons.wikimedia.org/wiki/File:Automated_external_defibrillator_(AED)_Automatyczny_defibrylator_zewn%C4%99trzny,_Tomasz%C3%B3w_Mazowiecki,_Poland.jpg |
| offer-bookshop.jpg | Shelves in Constant Reader bookshop May 2026.jpg | Nick-D | CC BY-SA 4.0 | https://creativecommons.org/licenses/by-sa/4.0 | https://commons.wikimedia.org/wiki/File:Shelves_in_Constant_Reader_bookshop_May_2026.jpg |
| offer-cafe.jpg | Coffee in Montreal (Unsplash).jpg | Luke Chesser lukechesser | CC0 | http://creativecommons.org/publicdomain/zero/1.0/deed.en | https://commons.wikimedia.org/wiki/File:Coffee_in_Montreal_(Unsplash).jpg |
| offer-food.jpg | Pierogi ruskie Słupsk.jpg | MOs810 | CC BY 4.0 | https://creativecommons.org/licenses/by/4.0 | https://commons.wikimedia.org/wiki/File:Pierogi_ruskie_S%C5%82upsk.jpg |
| offer-hotel.jpg | Bed in hotel room 2.jpg | Kurt Kaiser | CC0 | http://creativecommons.org/publicdomain/zero/1.0/deed.en | https://commons.wikimedia.org/wiki/File:Bed_in_hotel_room_2.jpg |
| offer-pub.jpg | Dart board.jpg | Kurt Kaiser | CC0 | http://creativecommons.org/publicdomain/zero/1.0/deed.en | https://commons.wikimedia.org/wiki/File:Dart_board.jpg |
| offer-sport-shop.jpg | Soccer ball on grass.jpg | Speedrunz | CC BY 4.0 | https://creativecommons.org/licenses/by/4.0 | https://commons.wikimedia.org/wiki/File:Soccer_ball_on_grass.jpg |
