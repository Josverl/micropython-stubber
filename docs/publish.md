

# Publishing 

Publishing is done using [uv](https://docs.astral.sh/uv/) with the hatchling build backend.

For the CI release process, install and authenticate the GitHub CLI (`gh`) and
start from a clean working tree on `main`. Run `just release` to bump the
version, push the release commit, and dispatch the release workflow.

If dispatch fails **after** the commit is pushed, do not rerun `just release`:
that would bump the version again. Instead, open the repository's Actions page,
select the release workflow, and run it with the version and exact commit SHA
printed by the recipe. Check that the package version and bumpversion metadata
match in that commit before dispatching.

reqs: 
 - uv installed and on path
   `pipx install uv`  (or see https://docs.astral.sh/uv/getting-started/installation/)

 - the `bump-my-version` tool is run on demand via `uvx bump-my-version`

 - a PyPI API token, provided via environment variable:
    - **PyPI test**
        - get token from https://test.pypi.org/manage/account/token/
        - publish with `uv publish --publish-url https://test.pypi.org/legacy/ --token pypi-YYYYYYYY`
    - **PyPI Production**
        - get token from https://pypi.org/manage/account/token/
        - set `UV_PUBLISH_TOKEN=pypi-XXXXXXXX` (or pass `--token`)


 - bump version (updates the package source, `package.json` and `mip/*.json`)

    `uvx bump-my-version bump pre_release` 
    `uvx bump-my-version bump patch` 

 - build & publish 
    `uv build` 
    `uv publish --publish-url https://test.pypi.org/legacy/`   # test PyPI 
    `uv publish`                                                # production PyPI 


