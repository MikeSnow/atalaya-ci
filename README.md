# Atalaya CI

Workflows reutilizables y motor de [Atalaya](https://github.com/MikeSnow) para los repos **públicos**.
GitHub no deja que un repo público use workflows de un repo privado, así que esta es una copia pública de:

- `.github/workflows/check.yml` · comprobación diaria y CI de las PR
- `.github/workflows/release.yml` · versión nueva y publicación
- `.github/workflows/pr.yml` · título de la PR
- `.github/actions/atalaya` + `core/` · el motor que ejecuta el `atalaya.toml` de cada app

No se edita aquí: se sincroniza desde el repo principal (que sigue siendo privado, con la lista de apps y el panel).
Uso desde una app pública: `uses: MikeSnow/atalaya-ci/.github/workflows/check.yml@main`.
