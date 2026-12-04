# Atalaya CI

Workflows reutilizables y motor de Atalaya para los repos **públicos**. GitHub no deja que un repo público use
workflows de un repo privado, así que esta es una copia pública de:

- `.github/workflows/check.yml` · comprobación diaria y CI de las PR
- `.github/workflows/release.yml` · versión nueva y publicación
- `.github/workflows/pr.yml` · título de la PR
- `.github/actions/atalaya` + `core/` · el motor que ejecuta el `atalaya.toml` de cada app

No se edita aquí: se sincroniza solo desde el repo principal cuando sus tests pasan, y entonces se mueve `v1`.
Uso desde una app pública: `uses: MikeSnow/atalaya-ci/.github/workflows/check.yml@v1`.
