# Novel-france-downlader
<div align="center">

# 📖 Novel France Downloader

**Télécharge les web novels et light novels de [novelfrance.fr](https://novelfrance.fr/) et les convertit en EPUB 3 propre.**

![Python](https://img.shields.io/badge/Python-3.8%2B-3776AB?logo=python&logoColor=white)
![Dépendances](https://img.shields.io/badge/d%C3%A9pendances-aucune-brightgreen)
![EPUB](https://img.shields.io/badge/EPUB-3.0-8a2be2)
![Licence](https://img.shields.io/badge/licence-MIT-blue)

</div>

Un seul fichier Python, sans dépendance : il récupère les chapitres d'un roman
publié sur NovelFrance, les nettoie, puis fabrique un livre numérique lisible
hors ligne sur liseuse, téléphone, tablette ou ordinateur (Kobo, Apple Books,
Calibre, PocketBook, Kindle récent via *Envoyer vers Kindle*…).

---

## ✨ Ce que ça fait

- **Zéro dépendance** — Python 3.8+ et sa bibliothèque standard suffisent
  (Pillow est optionnel, uniquement pour convertir les images).
- **EPUB 3 soigné** — couverture, page de titre, résumé, sommaire cliquable
  (`nav` + `NCX` pour les anciennes liseuses), un fichier par chapitre, colophon.
- **Mise en page française** — lettrine, texte justifié, césure automatique,
  espaces insécables avant `; ! ? »`, guillemets « », points de suspension corrects.
- **Illustrations intégrées** — les images des chapitres sont téléchargées puis
  embarquées dans l'EPUB (les URL `/_next/image` du site sont résolues).
- **Reprise automatique** — les pages déjà téléchargées sont mises en cache :
  relancer la même commande reprend là où elle s'était arrêtée.
- **Téléchargement poli** — pause entre les requêtes (`--delay`) et nouvelles
  tentatives automatiques en cas d'erreur 429 / 5xx ou de timeout.
- **Mode interactif** — sans argument, le script demande l'URL puis le nombre
  de chapitres à récupérer.
- **Aperçu HTML** — `--preview` écrit un fichier HTML autonome pour vérifier la
  mise en page dans le navigateur avant d'ouvrir l'EPUB.

## 📦 Installation

Aucune installation : il suffit d'avoir **Python 3.8 ou plus récent**.

```bash
git clone https://github.com/Phil3504/Novel-france-downlader.git
cd Novel-france-downlader
python3 novelfrance_epub.py --help
```

Optionnel, pour convertir la couverture `.webp` en `.jpg` et redimensionner les
illustrations :

```bash
pip install pillow
```

## 🚀 Utilisation

### Mode interactif

```bash
python3 novelfrance_epub.py
```

Le script demande l'URL du novel, affiche ses informations, puis demande
combien de chapitres télécharger (`Entrée` = tous).

### En ligne de commande

```bash
# Les 25 premiers chapitres
python3 novelfrance_epub.py https://novelfrance.fr/novel/criminal-territory -n 25

# Les chapitres 10 à 40
python3 novelfrance_epub.py criminal-territory --start 10 --end 40

# Tout le roman, avec un nom de fichier imposé
python3 novelfrance_epub.py l-eveil-du-monde --all -o "L'Eveil du Monde.epub"

# Juste la liste des chapitres affichés par le site (ne télécharge rien)
python3 novelfrance_epub.py criminal-territory --toc

# Sans illustrations, avec un aperçu HTML de la mise en page
python3 novelfrance_epub.py criminal-territory -n 10 --no-images --preview
```

On peut passer soit l'URL complète, soit simplement le *slug* du roman
(`criminal-territory`).

### Sortie

```
epub/
├── criminal-territory_ch1-25.epub
└── criminal-territory_ch1-25_apercu.html   # uniquement avec --preview
```

Exemple d'affichage pendant le téléchargement :

```
→ Lecture de https://novelfrance.fr/novel/criminal-territory

  Criminal Territory
  Auteur : …
  Chapitres disponibles : 161
  Source : https://novelfrance.fr/novel/criminal-territory

  Téléchargement des chapitres 1 à 25…

  [1/25] chapitre 1… ✔ « … » (… car., reste ~…s)
  …

✓ EPUB créé : epub/criminal-territory_ch1-25.epub  (…, 25 chapitres)
```

## ⚙️ Options

| Option | Description |
| --- | --- |
| `url` | URL du novel (`https://novelfrance.fr/novel/<slug>`) ou son slug |
| `-n`, `--chapters N` | Nombre de chapitres à télécharger (à partir de `--start`) |
| `--start N` | Premier chapitre (défaut : `1`) |
| `--end N` | Dernier chapitre inclus (prioritaire sur `-n`) |
| `--all` | Tous les chapitres disponibles |
| `-o`, `--output FICHIER` | Chemin du fichier `.epub` final |
| `--outdir DOSSIER` | Dossier de sortie (défaut : `epub`) |
| `--delay SECONDES` | Pause entre deux requêtes (défaut : `1.0`) |
| `--cache DOSSIER` | Dossier de cache HTML (défaut : `.nf_cache`) |
| `--no-cache` | Ignorer le cache existant et tout retélécharger |
| `--no-images` | Ne pas inclure les illustrations des chapitres |
| `--no-cover` | Ne pas inclure la couverture |
| `--no-typography` | Désactiver les retouches typographiques françaises |
| `--title TITRE` | Forcer le titre du livre |
| `--author AUTEUR` | Forcer l'auteur |
| `--preview` | Écrire aussi un aperçu HTML de la mise en page |
| `--toc` | Afficher le sommaire du site et quitter |
| `-y`, `--yes` | Ne jamais poser de question (mode non interactif) |
| `-q`, `--quiet` | Sortie minimale |

## 📚 Ce que contient l'EPUB

```
mimetype
META-INF/container.xml
OEBPS/
├── content.opf          métadonnées : titre, auteur, résumé, source
├── nav.xhtml            sommaire EPUB 3
├── toc.ncx              sommaire de compatibilité (anciennes liseuses)
├── css/style.css        mise en page
├── images/              couverture + illustrations
└── text/
    ├── cover.xhtml
    ├── titlepage.xhtml
    ├── synopsis.xhtml
    ├── tocpage.xhtml
    ├── chap0001.xhtml … chapNNNN.xhtml
    └── colophon.xhtml
```

## 🔧 Comment ça marche

1. Lecture de la page du novel : titre, auteur, couverture, résumé, nombre de
   chapitres.
2. Téléchargement de chaque chapitre en suivant le lien « Suivant » de la page
   précédente (ou en incrémentant le numéro de chapitre).
3. Nettoyage du HTML : seul le contenu du chapitre est conservé ; boutons,
   scripts et blocs dupliqués sont retirés, tandis que l'emphase, les citations,
   les listes, les séparateurs et les images sont préservés.
4. Application de la typographie française.
5. Assemblage de l'EPUB (archive ZIP avec `mimetype` en première position et non
   compressé, comme l'exige la norme).

## ⚠️ À savoir

- **Sommaire du site** — la page d'un novel n'affiche que ses chapitres les plus
  récents : `--toc` ne montre donc que ceux-là. Le téléchargement, lui, se fait
  par numéro de chapitre (`/chapter-N`), ce qui permet de remonter au début avec
  `--start 1`.
- **Pages non accessibles** — le script ne se connecte pas au site : il ne lit
  que les pages publiques. Si un chapitre n'est pas accessible, le
  téléchargement s'arrête à ce chapitre.
- **Images** — sans Pillow, la couverture `.webp` est conservée telle quelle :
  la plupart des lecteurs récents la lisent, mais certaines liseuses anciennes
  non. `pip install pillow` règle le problème.
- **Cache** — le dossier `.nf_cache` conserve les pages déjà récupérées. Pour
  forcer un nouveau téléchargement, utilise `--no-cache`.
- **Courtoisie** — la pause par défaut d'une seconde entre les requêtes évite de
  surcharger le site. Évite de la mettre à `0` sur un roman complet.
- **Structure du site** — le script s'appuie sur le HTML de NovelFrance
  (`div.chapter-content`, liens `/chapter-N`, balises meta…). Si le site change
  de mise en page, une adaptation sera nécessaire.

## ⚖️ Avertissement

Cet outil est destiné à un **usage personnel** de lecture hors ligne. Les textes
restent la propriété de leurs auteurs et de NovelFrance : le meilleur moyen de
les soutenir reste de lire sur le site et d'acheter les tomes lorsqu'ils sont
édités. Le script ne contourne aucun accès payant et se contente de récupérer
les pages publiques, avec une pause entre chaque requête.

## 🤝 Contribution

Les issues et les pull requests sont les bienvenues. Le projet tient en un seul
fichier : avant de proposer une modification, vérifie que
`python3 novelfrance_epub.py --help` fonctionne et que l'EPUB généré s'ouvre
correctement dans ton lecteur.

## 📄 Licence

Le code est distribué sous licence [MIT](LICENSE). Les textes téléchargés, eux,
restent la propriété de leurs auteurs (voir l'avertissement ci-dessus).

## 🇬🇧 English summary

**Novel France Downloader** fetches web novels and light novels from
[novelfrance.fr](https://novelfrance.fr/) and turns them into clean EPUB 3
files: cover, title page, synopsis, clickable table of contents, one file per
chapter, embedded illustrations and French typography.

- Single Python file, **no dependencies** (Python 3.8+; Pillow is optional).
- Resumable thanks to an on-disk HTML cache, polite rate limiting and retries.
- Usage: `python3 novelfrance_epub.py <url-or-slug> -n 25` — see the options
  table above (in French) or run `python3 novelfrance_epub.py --help`.
