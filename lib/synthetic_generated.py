"""Generator miesięcznego bloku syntetycznych wydarzeń (klucze `gen-*`).

Blok uzupełnia ręcznie opisane wydarzenia zestawu tak, aby każdy z dni 1–30 po dniu
seeda miał kilkanaście wydarzeń. Wynik jest deterministyczny: każdy wybór (rodzaj,
miejsce, godzina, dostęp, cena, przesunięcie współrzędnych) wynika z SHA-256 klucza
slotu, a nie z generatora liczb losowych zależnego od wersji Pythona. Ten sam rdzeń
zestawu daje zawsze ten sam blok, co sprawdza test.

Klucz ma postać `gen-<rodzaj>-<miasto>-<nnn>`, więc eval i e2e mogą rozpoznać rodzaj
wydarzenia bez dodatkowego pola w kontrakcie zestawu.
"""
import hashlib

GENERATED_PREFIX = 'gen-'
DAYS = 30
# Liczba wydarzeń bloku na dzień (dayOffset 1–30). Pierwszy tydzień ma mniej, bo rdzeń
# zestawu ma w nim najwięcej wydarzeń; dni 12, 18, 24 i 30 mają o jedno więcej.
DAY_COUNTS = {day: 15 if day <= 7 else 18 if day in (12, 18, 24, 30) else 17 for day in range(1, DAYS + 1)}
WARSAW_SHARE = 0.7
COORDINATE_STEP = 0.0001

CITY_NAMES = {
    'warsaw': ('Warszawa', 'Warsaw'),
    'krakow': ('Kraków', 'Krakow'),
    'wroclaw': ('Wrocław', 'Wroclaw'),
}

# Miejsca per miasto: dzielnica, publiczna nazwa terenu plenerowego i punkt odniesienia.
# Punkty w Warszawie leżą poza obszarami pragaCluster, centerDense i emptyArea zestawu.
VENUES = {
    'warsaw': [
        ('Mokotów', 'Park Arkadia', 'Arkadia Park', 52.1990, 21.0240),
        ('Ochota', 'Park Szczęśliwicki', 'Szczęśliwicki Park', 52.2180, 20.9620),
        ('Wola', 'Park Moczydło', 'Moczydło Park', 52.2390, 20.9520),
        ('Żoliborz', 'Park Kaskada', 'Kaskada Park', 52.2690, 20.9850),
        ('Bielany', 'Las Bielański', 'Bielany Forest', 52.2930, 20.9580),
        ('Ursynów', 'Park im. Romana Kozłowskiego', 'Kozłowski Park', 52.1470, 21.0450),
        ('Wilanów', 'Błonia Wilanowskie', 'Wilanów Meadows', 52.1610, 21.0880),
        ('Gocław', 'Park nad Balatonem', 'Balaton Park', 52.2290, 21.0930),
        ('Targówek', 'Park Bródnowski', 'Bródno Park', 52.2860, 21.0330),
        ('Białołęka', 'Park Picassa', 'Picasso Park', 52.3150, 20.9700),
        ('Bemowo', 'Fort Bema', 'Fort Bem', 52.2550, 20.9250),
        ('Ursus', 'Park Czechowicki', 'Czechowice Park', 52.1950, 20.8850),
        ('Włochy', 'Park Kombatantów', 'Veterans Park', 52.1940, 20.9200),
        ('Wawer', 'Las Sobieskiego', 'Sobieski Forest', 52.2150, 21.1550),
        ('Rembertów', 'Park Rembertowski', 'Rembertów Park', 52.2600, 21.1500),
        ('Powiśle', 'Bulwar Flotylli Wiślanej', 'Vistula Flotilla Boulevard', 52.2380, 21.0330),
        ('Muranów', 'Park Krasińskich', 'Krasiński Garden', 52.2470, 20.9930),
        ('Stare Miasto', 'Podzamcze', 'Podzamcze Gardens', 52.2490, 21.0120),
        ('Służewiec', 'Park Dreszera', 'Dreszer Park', 52.1800, 20.9950),
        ('Natolin', 'Park Natoliński', 'Natolin Park', 52.1400, 21.0700),
        ('Saska Kępa', 'Park Polińskiego', 'Poliński Park', 52.2330, 21.0610),
        ('Kamionek', 'Park Znicza', 'Znicz Park', 52.2450, 21.0620),
        ('Szczęśliwice', 'Górka Szczęśliwicka', 'Szczęśliwice Hill', 52.2110, 20.9700),
        ('Sadyba', 'Fort Czerniakowski', 'Czerniaków Fort', 52.1880, 21.0620),
    ],
    'krakow': [
        ('Błonia', 'Błonia Krakowskie', 'Kraków Common', 50.0600, 19.9100),
        ('Kazimierz', 'Plac Nowy', 'Nowy Square', 50.0500, 19.9470),
        ('Nowa Huta', 'Zalew Nowohucki', 'Nowa Huta Lagoon', 50.0720, 20.0370),
        ('Podgórze', 'Park Bednarskiego', 'Bednarski Park', 50.0430, 19.9580),
        ('Bronowice', 'Park Młynówka Królewska', 'Royal Młynówka Park', 50.0820, 19.8900),
        ('Zabłocie', 'Bulwar Podolski', 'Podolski Boulevard', 50.0480, 19.9640),
        ('Krowodrza', 'Park Krowoderski', 'Krowodrza Park', 50.0780, 19.9200),
        ('Dębniki', 'Bulwar Poleski', 'Poleski Boulevard', 50.0450, 19.9300),
    ],
    'wroclaw': [
        ('Szczytniki', 'Park Szczytnicki', 'Szczytnicki Park', 51.1130, 17.0780),
        ('Nadodrze', 'Bulwar Xawerego Dunikowskiego', 'Dunikowski Boulevard', 51.1210, 17.0330),
        ('Ołbin', 'Park Słowackiego', 'Słowacki Park', 51.1120, 17.0450),
        ('Krzyki', 'Park Południowy', 'South Park', 51.0850, 17.0100),
        ('Leśnica', 'Park Leśnicki', 'Leśnica Park', 51.1450, 16.8650),
        ('Psie Pole', 'Park Wschodni', 'East Park', 51.1450, 17.1000),
        ('Biskupin', 'Park Szczytnicki od strony Biskupina', 'Szczytnicki Park, Biskupin side', 51.1020, 17.1050),
        ('Grabiszyn', 'Park Grabiszyński', 'Grabiszyn Park', 51.0900, 16.9900),
    ],
}

# Rodzaje wydarzeń bloku. Bez jazzu: scenariusze AI z darmowym jazzem w sobotę mają
# dokładne liczności. Pola: rodzaj, zdjęcie, kategorie, plener, nazwa miejsca zamkniętego
# (PL, EN), godziny, czas trwania, wagi dostępu (FREE, PAID, UNKNOWN), cena PLN,
# waga wyboru, tytuły (PL, EN) i opisy (PL, EN).
KINDS = [
    ('theatre', 'theatre', ['THEATER'], False, ('Scena Synthetic', 'Synthetic Stage'), ('19:00', '19:30', '20:00'), 150,
     (0, 9, 1), (40, 120), 5,
     [('Spektakl komediowy', 'Comedy play'), ('Dramat współczesny', 'Contemporary drama'),
      ('Teatr w ruchu', 'Physical theatre')],
     [('Wieczorny spektakl teatralny w kameralnej sali. Na scenie zespół aktorski z repertuarem współczesnym.',
       'Evening theatre performance in an intimate hall, staged by a contemporary repertory company.'),
      ('Przedstawienie teatralne z krótką rozmową z twórcami po spektaklu.',
       'Theatre performance followed by a short talk with the creators.')]),
    ('opera', 'opera', ['MUSIC', 'THEATER'], False, ('Sala Operowa Synthetic', 'Synthetic Opera Hall'), ('18:30', '19:00'),
     180, (0, 1, 0), (80, 260), 2,
     [('Wieczór operowy', 'Opera evening'), ('Arie operowe przy fortepianie', 'Opera arias with piano')],
     [('Spektakl operowy z orkiestrą i chórem, śpiewany w oryginale z napisami.',
       'Opera performance with orchestra and choir, sung in the original language with surtitles.')]),
    ('cinema', 'cinema', ['CINEMA'], False, ('Kino Synthetic', 'Synthetic Cinema'), ('17:30', '20:00', '21:15'), 130,
     (1, 8, 1), (18, 32), 5,
     [('Pokaz filmowy', 'Film screening'), ('Kino klasyki', 'Classic film night'), ('Przegląd filmów krótkometrażowych', 'Short film showcase')],
     [('Seans filmowy w kameralnej sali kinowej, po projekcji dyskusja o filmie.',
       'Film screening in a small cinema hall, followed by a discussion about the film.'),
      ('Pokaz wybranych filmów z cyklu klubu filmowego dzielnicy.',
       'Screening of selected films from the district film club series.')]),
    ('open-air-cinema', 'open-air-cinema', ['CINEMA'], True, None, ('20:30', '21:00'), 140, (7, 2, 1), (10, 20), 3,
     [('Kino plenerowe', 'Open-air cinema'), ('Film pod gwiazdami', 'Film under the stars')],
     [('Seans filmowy na dużym ekranie pod gołym niebem. Weź koc lub leżak.',
       'Film screening on a big outdoor screen. Bring a blanket or a deckchair.')]),
    ('standup', 'standup', ['CABARET'], False, ('Klub Synthetic', 'Synthetic Club'), ('19:30', '20:00', '21:00'), 100,
     (1, 8, 1), (30, 70), 4,
     [('Stand-up wieczorem', 'Stand-up evening'), ('Kabaret na żywo', 'Live cabaret'), ('Open mic komediowy', 'Comedy open mic')],
     [('Wieczór stand-upu z kilkoma komikami i krótkimi występami gości.',
       'Stand-up comedy night with several comedians and short guest sets.')]),
    ('rock-concert', 'rock-concert', ['MUSIC'], False, ('Klub Muzyczny Synthetic', 'Synthetic Music Club'), ('19:00', '20:00', '20:30'),
     150, (1, 8, 1), (35, 90), 5,
     [('Koncert rockowy', 'Rock concert'), ('Wieczór gitarowy', 'Guitar night'), ('Koncert indie', 'Indie concert')],
     [('Koncert zespołu rockowego w klubie muzycznym, nagłośnienie na żywo i dobra akustyka.',
       'Rock band concert in a music club with live sound and good acoustics.'),
      ('Dwa zespoły gitarowe grające autorskie utwory.', 'Two guitar bands playing original songs.')]),
    ('classical-concert', 'classical-concert', ['MUSIC'], False, ('Sala Koncertowa Synthetic', 'Synthetic Concert Hall'),
     ('18:00', '19:00', '19:30'), 110, (2, 7, 1), (30, 120), 4,
     [('Koncert kameralny', 'Chamber concert'), ('Kwartet smyczkowy', 'String quartet'), ('Recital fortepianowy', 'Piano recital')],
     [('Koncert muzyki klasycznej w wykonaniu zespołu kameralnego.',
       'Classical music concert performed by a chamber ensemble.'),
      ('Recital z utworami kompozytorów klasycznych i romantycznych.',
       'Recital with works by classical and romantic composers.')]),
    ('organ-concert', 'organ-concert', ['MUSIC'], False, ('Sala Organowa Synthetic', 'Synthetic Organ Hall'), ('18:00', '19:00'),
     75, (6, 3, 1), (20, 50), 2,
     [('Koncert organowy', 'Organ concert'), ('Wieczór muzyki organowej', 'Organ music evening')],
     [('Koncert muzyki organowej w sali o dobrej akustyce.', 'Organ music concert in a hall with good acoustics.')]),
    ('club-night', 'club-night', ['CLUBBING'], False, ('Klub Synthetic', 'Synthetic Club'), ('22:00', '23:00'), 300,
     (2, 7, 1), (25, 60), 4,
     [('Noc w klubie', 'Club night'), ('Impreza elektroniczna', 'Electronic party'), ('Noc house', 'House night')],
     [('Nocna impreza klubowa z muzyką elektroniczną i setami DJ-ów.',
       'Late-night club party with electronic music and DJ sets.')]),
    ('dance', 'dance', ['DANCING'], False, ('Studio Tańca Synthetic', 'Synthetic Dance Studio'), ('18:00', '19:30', '20:00'), 120,
     (2, 7, 1), (25, 60), 4,
     [('Wieczór salsy', 'Salsa evening'), ('Potańcówka swingowa', 'Swing dance social'), ('Lekcja tańca towarzyskiego', 'Ballroom dance class')],
     [('Wieczór tańca z krótką lekcją dla początkujących i otwartym parkietem.',
       'Dance evening with a short beginner lesson and an open floor.')]),
    ('yoga', 'yoga', ['FITNESS'], True, None, ('07:30', '09:00', '18:30'), 75, (6, 3, 1), (20, 40), 4,
     [('Joga w parku', 'Yoga in the park'), ('Poranna joga', 'Morning yoga'), ('Joga dla początkujących', 'Yoga for beginners')],
     [('Zajęcia jogi na świeżym powietrzu dla wszystkich poziomów. Weź matę.',
       'Outdoor yoga class for all levels. Bring a mat.')]),
    ('fitness-workout', 'fitness-workout', ['FITNESS'], False, ('Klub Fitness Synthetic', 'Synthetic Fitness Club'),
     ('07:00', '17:30', '19:00'), 60, (3, 6, 1), (20, 45), 3,
     [('Trening obwodowy', 'Circuit training'), ('Trening z kettlebell', 'Kettlebell workout')],
     [('Godzinny trening siłowo-wytrzymałościowy pod okiem trenera.',
       'One-hour strength and conditioning workout led by a coach.')]),
    ('running', 'running', ['SPORT'], True, None, ('07:00', '09:00', '18:00'), 90, (7, 2, 1), (20, 60), 4,
     [('Bieg w parku', 'Park run'), ('Trening biegowy', 'Running training'), ('Bieg na 5 km', '5 km run')],
     [('Wspólny bieg rekreacyjny po parkowych alejkach, tempo dla każdego.',
       'Group recreational run along park paths at an easy pace for everyone.')]),
    ('cycling', 'cycling', ['SPORT'], True, None, ('09:00', '10:00', '17:00'), 150, (7, 2, 1), (20, 40), 3,
     [('Wycieczka rowerowa', 'Bike tour'), ('Rodzinny przejazd rowerowy', 'Family bike ride')],
     [('Rekreacyjny przejazd rowerowy z przewodnikiem po ścieżkach dzielnicy.',
       'Guided recreational bike ride along the district cycle paths.')]),
    ('climbing', 'climbing', ['SPORT'], False, ('Ścianka Synthetic', 'Synthetic Climbing Wall'), ('17:00', '18:30'), 120,
     (1, 8, 1), (30, 60), 2,
     [('Bouldering dla początkujących', 'Bouldering for beginners'), ('Wieczór wspinaczkowy', 'Climbing evening')],
     [('Zajęcia wspinaczkowe na ściance z instruktorem, sprzęt na miejscu.',
       'Indoor climbing session with an instructor, equipment provided.')]),
    ('kayak', 'kayak', ['SPORT'], True, None, ('10:00', '11:00', '15:00'), 150, (1, 8, 1), (40, 90), 2,
     [('Spływ kajakowy', 'Kayak trip'), ('Kajaki dla początkujących', 'Kayaking for beginners')],
     [('Spływ kajakowy z instruktorem, kapoki i sprzęt na miejscu.',
       'Guided kayak trip, life jackets and equipment provided on site.')]),
    ('volleyball', 'volleyball', ['SPORT_GAMES'], False, ('Hala Sportowa Synthetic', 'Synthetic Sports Hall'), ('18:00', '19:30'),
     120, (5, 4, 1), (15, 30), 3,
     [('Amatorska siatkówka', 'Amateur volleyball'), ('Turniej siatkówki', 'Volleyball tournament')],
     [('Otwarte granie w siatkówkę dla amatorów, drużyny dobierane na miejscu.',
       'Open amateur volleyball, teams formed on site.')]),
    ('football', 'football', ['SPORT_GAMES'], True, None, ('17:00', '18:00', '10:00'), 120, (6, 3, 1), (10, 25), 3,
     [('Amatorski mecz piłki nożnej', 'Amateur football match'), ('Turniej piłkarski', 'Five-a-side tournament')],
     [('Mecz piłki nożnej dla amatorów na boisku dzielnicowym.',
       'Amateur football match on the district pitch.')]),
    ('tennis', 'tennis', ['SPORT'], True, None, ('09:00', '17:00', '18:30'), 120, (1, 8, 1), (30, 70), 2,
     [('Turniej tenisa amatorskiego', 'Amateur tennis tournament'), ('Otwarte korty tenisowe', 'Open tennis courts')],
     [('Gra w tenisa dla amatorów, rakiety do wypożyczenia na miejscu.',
       'Amateur tennis session, rackets available to borrow on site.')]),
    ('board-games', 'board-games', ['CARD_GAMES'], False, ('Kawiarnia Planszowa Synthetic', 'Synthetic Board Game Café'),
     ('17:00', '18:00', '19:00'), 180, (5, 4, 1), (10, 25), 4,
     [('Wieczór gier planszowych', 'Board game night'), ('Planszówki dla każdego', 'Board games for everyone')],
     [('Wieczór gier planszowych z biblioteką kilkuset tytułów i animatorem gier.',
       'Board game evening with a library of hundreds of titles and a game host.')]),
    ('chess', 'chess', ['CARD_GAMES'], False, ('Klub Szachowy Synthetic', 'Synthetic Chess Club'), ('17:00', '18:00'), 180,
     (5, 4, 1), (10, 30), 2,
     [('Turniej szachowy', 'Chess tournament'), ('Szachy szybkie', 'Rapid chess')],
     [('Otwarty turniej szachów szybkich dla graczy w każdym wieku.',
       'Open rapid chess tournament for players of all ages.')]),
    ('games-tech', 'games-tech', ['DIGITAL_GAMES'], False, ('Centrum Technologii Synthetic', 'Synthetic Tech Hub'),
     ('18:00', '18:30'), 150, (6, 3, 1), (20, 80), 4,
     [('Spotkanie twórców gier', 'Game developers meetup'), ('Meetup programistów', 'Developers meetup'),
      ('Turniej e-sportowy', 'Esports tournament')],
     [('Spotkanie branży gier i technologii z krótkimi prezentacjami i networkingiem.',
       'Games and tech industry meetup with short talks and networking.')]),
    ('kids-workshop', 'kids-workshop', ['CHILDREN_EDUCATION'], False, ('Dom Kultury Synthetic', 'Synthetic Community Centre'),
     ('10:00', '11:00', '16:00'), 90, (5, 4, 1), (15, 40), 4,
     [('Warsztaty naukowe dla dzieci', 'Science workshop for kids'), ('Kreatywne zajęcia dla dzieci', 'Creative class for kids')],
     [('Zajęcia dla dzieci w wieku 6–10 lat z prostymi eksperymentami i zabawą.',
       'Hands-on session for children aged 6 to 10 with simple experiments and play.')]),
    ('puppet-theatre', 'puppet-theatre', ['CHILDREN_EDUCATION', 'THEATER'], False, ('Teatr Lalek Synthetic', 'Synthetic Puppet Theatre'),
     ('11:00', '12:00', '16:00'), 60, (1, 8, 1), (20, 35), 2,
     [('Teatrzyk lalkowy dla dzieci', 'Puppet show for kids'), ('Bajka w teatrze lalek', 'Fairy tale puppet theatre')],
     [('Przedstawienie lalkowe dla najmłodszych widzów i ich rodziców.',
       'Puppet theatre performance for young children and their parents.')]),
    ('astronomy', 'astronomy', ['CHILDREN_EDUCATION'], True, None, ('20:00', '21:00'), 120, (6, 3, 1), (15, 30), 2,
     [('Pokaz nieba przez teleskop', 'Telescope sky show'), ('Noc astronomiczna', 'Astronomy night')],
     [('Obserwacje nieba przez teleskopy z komentarzem popularyzatora astronomii.',
       'Stargazing through telescopes with commentary from an astronomy educator.')]),
    ('lecture', 'lecture', ['OTHER'], False, ('Aula Synthetic', 'Synthetic Lecture Hall'), ('17:00', '18:00', '19:00'), 90,
     (7, 2, 1), (10, 30), 4,
     [('Wykład popularnonaukowy', 'Popular science lecture'), ('Wykład o historii miasta', 'Lecture on city history')],
     [('Otwarty wykład z pytaniami publiczności na koniec.', 'Open lecture with audience questions at the end.')]),
    ('book-club', 'book-club', ['OTHER'], False, ('Biblioteka Synthetic', 'Synthetic Library'), ('17:30', '18:00', '18:30'), 90,
     (7, 1, 2), (10, 20), 3,
     [('Dyskusyjny klub książki', 'Book club discussion'), ('Spotkanie autorskie', 'Author meeting')],
     [('Spotkanie miłośników literatury i rozmowa o książce miesiąca.',
       'Meeting of book lovers and a conversation about the book of the month.')]),
    ('coffee-meetup', 'coffee-meetup', ['OTHER'], False, ('Kawiarnia Synthetic', 'Synthetic Café'), ('10:00', '17:00', '18:00'),
     120, (5, 2, 3), (10, 25), 3,
     [('Wymiana językowa przy kawie', 'Language exchange over coffee'), ('Spotkanie sąsiedzkie', 'Neighbourhood meetup')],
     [('Nieformalne spotkanie przy kawie dla osób, które chcą poznać nowych ludzi z okolicy.',
       'Informal coffee meetup for people who want to meet others from the area.')]),
    ('exhibition', 'exhibition', ['PAINT'], False, ('Galeria Synthetic', 'Synthetic Gallery'), ('11:00', '12:00', '17:00'), 240,
     (4, 4, 2), (15, 35), 4,
     [('Wystawa rzeźby', 'Sculpture exhibition'), ('Oprowadzanie po galerii rzeźby', 'Guided sculpture gallery tour'),
      ('Rzeźba dawna i nowa', 'Old and new sculpture')],
     [('Wystawa rzeźby z oprowadzaniem kuratorskim.', 'Sculpture exhibition with a curator-led tour.')]),
    ('sketching', 'painting', ['PAINT'], False, ('Pracownia Synthetic', 'Synthetic Studio'), ('17:00', '18:00'), 120,
     (3, 6, 1), (40, 90), 2,
     [('Warsztaty rysunku', 'Drawing workshop'), ('Szkicowanie dla dorosłych', 'Sketching for adults')],
     [('Warsztaty rysunku ołówkiem i węglem dla dorosłych, materiały na miejscu.',
       'Pencil and charcoal drawing workshop for adults, materials provided.')]),
    ('ceramics', 'ceramics', ['PAINT'], False, ('Pracownia Ceramiki Synthetic', 'Synthetic Ceramics Studio'), ('11:00', '17:30'),
     150, (1, 8, 1), (80, 160), 3,
     [('Warsztaty ceramiki', 'Pottery workshop'), ('Toczenie na kole garncarskim', 'Wheel throwing class')],
     [('Warsztaty lepienia z gliny dla początkujących, wypał prac w pracowni.',
       'Beginner clay workshop, pieces are fired in the studio kiln.')]),
    ('street-art', 'street-art', ['PAINT', 'CITY_TRIP'], True, None, ('11:00', '15:00'), 120, (5, 4, 1), (20, 40), 2,
     [('Spacer szlakiem murali', 'Mural trail walk'), ('Street art na ulicach dzielnicy', 'Street art of the district')],
     [('Spacer z przewodnikiem po muralach i sztuce ulicznej dzielnicy.',
       'Guided walk along the murals and street art of the district.')]),
    ('city-walk', 'city-walk', ['CITY_TRIP'], True, None, ('10:00', '12:00', '16:00'), 120, (5, 4, 1), (20, 45), 4,
     [('Spacer z przewodnikiem', 'Guided walk'), ('Historia dzielnicy na spacerze', 'District history walk')],
     [('Spacer z przewodnikiem po ciekawych miejscach i historii dzielnicy.',
       'Guided walk through interesting places and the history of the district.')]),
    ('photo-walk', 'photo-walk', ['CITY_TRIP'], True, None, ('09:00', '16:00', '18:00'), 150, (4, 5, 1), (30, 70), 2,
     [('Spacer fotograficzny', 'Photo walk'), ('Fotografia miejska w praktyce', 'Street photography practice')],
     [('Spacer z fotografem i ćwiczenia z kompozycji kadru, aparat lub telefon.',
       'Walk with a photographer and framing exercises, camera or phone.')]),
    ('botanical-garden', 'botanical-garden', ['CITY_TRIP'], True, None, ('10:00', '12:00'), 120, (3, 6, 1), (10, 25), 2,
     [('Spacer przyrodniczy', 'Nature walk'), ('Rośliny w mieście', 'Plants in the city')],
     [('Spacer przyrodniczy z opowieścią o roślinach i pielęgnacji miejskiej zieleni.',
       'Nature walk with stories about plants and the care of urban greenery.')]),
    ('food-market', 'food-market', ['OTHER'], True, None, ('11:00', '12:00'), 360, (8, 0, 2), None, 4,
     [('Targ śniadaniowy', 'Breakfast market'), ('Festiwal jedzenia ulicznego', 'Street food festival'),
      ('Targ lokalnych producentów', 'Local producers market')],
     [('Targ z jedzeniem od lokalnych kucharzy i producentów, stoliki na świeżym powietrzu.',
       'Market with food from local cooks and producers, outdoor tables.')]),
    ('cooking-class', 'cooking-class', ['OTHER'], False, ('Studio Kulinarne Synthetic', 'Synthetic Cooking Studio'),
     ('17:00', '18:00'), 180, (0, 9, 1), (90, 200), 3,
     [('Warsztaty kulinarne', 'Cooking class'), ('Kuchnia włoska w praktyce', 'Italian cooking class'),
      ('Pierogi od podstaw', 'Dumplings from scratch')],
     [('Warsztaty gotowania z szefem kuchni i wspólna degustacja przygotowanych dań.',
       'Cooking class with a chef and a shared tasting of the dishes.')]),
    ('flea-market', 'flea-market', ['OTHER'], True, None, ('09:00', '10:00'), 300, (7, 0, 3), None, 3,
     [('Pchli targ', 'Flea market'), ('Targ staroci', 'Vintage market')],
     [('Pchli targ z rzeczami vintage, książkami i płytami.', 'Flea market with vintage items, books and records.')]),
    ('picnic', 'picnic', ['OTHER'], True, None, ('12:00', '13:00'), 240, (8, 0, 2), None, 3,
     [('Piknik sąsiedzki', 'Neighbourhood picnic'), ('Piknik rodzinny', 'Family picnic')],
     [('Piknik na trawie z grami dla dzieci i muzyką na żywo.', 'Picnic on the grass with games for children and live music.')]),
    ('first-aid', 'first-aid', ['MEDICAL'], False, ('Dom Kultury Synthetic', 'Synthetic Community Centre'), ('10:00', '17:00'), 180,
     (6, 3, 1), (40, 90), 2,
     [('Kurs pierwszej pomocy', 'First aid course'), ('Pierwsza pomoc z AED', 'First aid with AED')],
     [('Praktyczny kurs pierwszej pomocy z ćwiczeniami na fantomie i obsługą AED.',
       'Practical first aid course with mannequin practice and AED use.')]),
    ('classic-cars', 'classic-cars', ['CARS'], True, None, ('10:00', '11:00'), 300, (6, 3, 1), (10, 20), 1,
     [('Zlot klasycznych samochodów', 'Classic car meet')],
     [('Wystawa klasycznych samochodów z rozmowami z właścicielami.', 'Classic car show with owner talks.')]),
]

INDOOR_ADDRESS_START = 100

# Typ terenu plenerowego; domyślnie park. Rodzaje plenerowe z KIND_PLACES trafiają tylko
# na pasujący teren (kajaki nad wodą, korty i boiska nie na placu ani w lesie).
PLACE_TYPES = {
    'Bulwar Flotylli Wiślanej': 'river', 'Zalew Nowohucki': 'river', 'Bulwar Podolski': 'river',
    'Bulwar Poleski': 'river', 'Bulwar Xawerego Dunikowskiego': 'river',
    'Plac Nowy': 'square', 'Podzamcze': 'square',
    'Las Bielański': 'forest', 'Las Sobieskiego': 'forest',
    'Fort Bema': 'fort', 'Fort Czerniakowski': 'fort',
}
KIND_PLACES = {
    'kayak': {'river'},
    'botanical-garden': {'park', 'forest'},
    'astronomy': {'park', 'forest', 'fort', 'river'},
    'tennis': {'park'},
    'football': {'park', 'fort'},
    'yoga': {'park', 'forest', 'river'},
    'running': {'park', 'forest', 'river', 'fort'},
    'cycling': {'park', 'forest', 'river'},
    'picnic': {'park', 'forest', 'river', 'fort'},
}


def _digest(text):
    return int.from_bytes(hashlib.sha256(text.encode('utf-8')).digest()[:8], 'big')


def _pick(options, salt):
    return options[_digest(salt) % len(options)]


def _weighted(weights, salt):
    point = _digest(salt) % sum(weights)
    for index, weight in enumerate(weights):
        if point < weight:
            return index
        point -= weight
    raise AssertionError('weights')


def city_plan():
    """Lista slotów (dzień, miasto) dla całego bloku: ok. 70% Warszawa, reszta Kraków i Wrocław."""
    slots = []
    for day, count in DAY_COUNTS.items():
        warsaw = round(count * WARSAW_SHARE)
        rest = count - warsaw
        first, second = ('krakow', 'wroclaw') if day % 2 else ('wroclaw', 'krakow')
        cities = ['warsaw'] * warsaw + [first] * ((rest + 1) // 2) + [second] * (rest // 2)
        slots.extend((day, city) for city in cities)
    return slots


def _in_any(lat, lng, areas):
    return any(a['south'] <= lat <= a['north'] and a['west'] <= lng <= a['east'] for a in areas)


def _place(city, kind, slot_key, taken, areas):
    allowed = KIND_PLACES.get(kind)
    venues = [v for v in VENUES[city] if allowed is None or PLACE_TYPES.get(v[1], 'park') in allowed]
    district, park_pl, park_en, lat, lng = _pick(venues, f'{slot_key}:venue')
    lat = round(lat + ((_digest(f'{slot_key}:lat') % 61) - 30) * COORDINATE_STEP, 4)
    lng = round(lng + ((_digest(f'{slot_key}:lng') % 61) - 30) * COORDINATE_STEP, 4)
    # Rozłączne współrzędne: przesuń o krok, aż punkt będzie wolny i poza obszarami testów mapy.
    while (lat, lng) in taken or _in_any(lat, lng, areas):
        lng = round(lng + COORDINATE_STEP, 4)
    taken.add((lat, lng))
    return district, park_pl, park_en, lat, lng


def _event(kind, city, day, number, taken, titles, areas):
    (name, image, categories, outdoor, indoor_name, times, duration, access_weights, price_range, _weight,
     title_options, description_options) = kind
    key = f'{GENERATED_PREFIX}{name}-{city}-{number:03d}'
    district, park_pl, park_en, lat, lng = _place(city, name if outdoor else None, key, taken, areas)
    city_pl, city_en = CITY_NAMES[city]
    access = ('FREE', 'PAID', 'UNKNOWN')[_weighted(access_weights, f'{key}:access')]
    if outdoor:
        venue = park_pl
        address = f'{park_pl}, {city_pl}'
        place_pl, place_en = f'{park_pl}', park_en
    else:
        venue = f'{indoor_name[0]} {district}'
        address = f'ul. Syntetyczna {INDOOR_ADDRESS_START + _digest(key + ":address") % 800}, {city_pl}'
        place_pl, place_en = venue, f'{indoor_name[1]} {district}'
    title_pl, title_en = _pick(title_options, f'{key}:title')
    title_pl, title_en = f'{title_pl}: {place_pl}', f'{title_en}: {place_en}'
    edition = 1
    base_pl, base_en = title_pl, title_en
    while title_pl in titles:
        edition += 1
        title_pl, title_en = f'{base_pl} ({edition}. edycja)', f'{base_en} (edition {edition})'
    titles.add(title_pl)
    desc_pl, desc_en = _pick(description_options, f'{key}:description')
    price = None
    if access == 'PAID':
        low, high = price_range
        minimum = low + (_digest(f'{key}:price') % (high - low + 1)) // 5 * 5
        price = {'min': minimum, 'max': minimum + (0 if outdoor else 10 * (_digest(f'{key}:spread') % 3)),
                 'currency': 'PLN'}
        desc_pl += f' Bilety od {minimum} zł.'
        desc_en += f' Tickets from {minimum} PLN.'
    elif access == 'FREE':
        desc_pl += ' Wstęp wolny.'
        desc_en += ' Free entry.'
    else:
        desc_pl += ' Zasady wejścia poda organizator.'
        desc_en += ' Entry details from the organiser.'
    desc_pl += f' {city_pl}, {district}.'
    desc_en += f' {city_en}, {district}.'
    return {
        'key': key, 'image': image, 'title': {'pl': title_pl, 'en': title_en},
        'description': {'pl': desc_pl, 'en': desc_en}, 'categories': list(categories), 'access': access,
        'price': price, 'city': city, 'venue': venue, 'address': address, 'latitude': lat, 'longitude': lng,
        'outdoor': outdoor,
        'schedule': {'dayOffset': day, 'time': _pick(times, f'{key}:time'), 'durationMinutes': duration},
        'scenarios': ['list-map-consistency'] if city == 'warsaw' else [],
    }


def generate(core_events, areas):
    """Blok `gen-*` dla rdzenia zestawu; rdzeń wyznacza zajęte współrzędne i tytuły."""
    taken = {(e['latitude'], e['longitude']) for e in core_events}
    titles = {e['title']['pl'] for e in core_events}
    excluded = [areas[name] for name in ('pragaCluster', 'centerDense', 'emptyArea')]
    weights = [kind[9] for kind in KINDS]
    numbers = {}
    events = []
    for index, (day, city) in enumerate(city_plan()):
        kind = KINDS[_weighted(weights, f'slot:{day}:{index}:{city}:kind')]
        counter = (kind[0], city)
        numbers[counter] = numbers.get(counter, 0) + 1
        events.append(_event(kind, city, day, numbers[counter], taken, titles, excluded))
    return events


def merge(dataset):
    """Zestaw z rdzeniem bez zmian i świeżo wygenerowanym blokiem `gen-*` na końcu."""
    core = [e for e in dataset['events'] if not e['key'].startswith(GENERATED_PREFIX)]
    return dict(dataset, events=core + generate(core, dataset['areas']))
