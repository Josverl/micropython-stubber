# Codemods

## What are codemods

Codemods are a way to modify the codebase in a way that is not a breaking change. Codemods are built on [LibCST][libcst] and are written in [Python][python].

Simply said codemods allow one to manipulate python sourcecode (.py and .pyi) files in a structured way withouth the complexities and limitations of using regexes.

## Provided codemods 

You can list the codemods that are provided by micopython stubber using the `libcst.tool`'s  `list` command.
``` bash
python -m libcst.tool list
```

 * add_comment.AddComment - Add comment(s) to each file
 * merge_docstub.MergeCommand - Merge the type-rich information from a doc-stub into a firmware stub

### Preserving existing contracts

A documentation class with no bases leaves the target's existing bases unchanged.
 - A source class decorated with `@mp_available` can deliberately replace the target bases with no bases.
 - An explicit source base replaces the target bases, including bases supplied through
`CHILD_PARENT_CLASS` in the RST reader. 
 - An explicit empty entry in that table emits `object` as the base to clear previous inheritance. 

Likewise, empty or placeholder documentation parameters do not erase meaningful
target parameters, even with `copy_params=True`. Decorate a source function or
method with `@mp_available` to explicitly override it with an empty signature.
Useful documentation parameters still replace target parameters when requested.
Generated `*args, **kwargs` and `*argv, **kwargs` signatures are both placeholders,
including on constructors. A documented no-argument signature can replace either;
neither placeholder should overwrite meaningful target parameters.

(frozen-stub-collisions)=
### Colliding frozen stubs

While a package is assembled, a frozen stub can have the same path as a richer merged stub copied before it.
Instead of overwriting it, the publisher merges the two (`stubber.publish.merge_collision`).
The frozen stub describes the actual source and stays the base; the merged stub only adds type annotations,
compatible overloads, missing typing bases and missing declarations.

`module.pyi` and `module/__init__.pyi` are two layouts for the same import.
If both occur, the publisher writes one initializer and keeps the package's
submodules. The same source precedence applies as for a same-path collision;
relative imports from a flat stub are adjusted for the initializer.

Conditional declarations keep their guards. When a compatible guarded
signature or overload set enriches an unconditional frozen declaration, the
frozen declaration remains the fallback outside that guard. An enrichment is
skipped if its imports or helper types would resolve to different bindings.

#### Annotations guessed from defaults

Frozen sources are often unannotated, so the generated frozen stub guesses a type from the default value,
for example `timing: int = 1` or `pin: Incomplete | None = None`.
Such a guess is replaced by a merged union that still includes it, such as `int | tuple[int, int, int, int]`.
Other concrete frozen annotations are kept.

Parameter kinds always follow the frozen source: a positional-only `/` that only the merged stub declares
is not added, because it would reject keyword calls that the frozen code accepts.

#### Variadic signatures

`(*args, **kwargs)` can mean two opposite things that look identical:

- a **placeholder**: the signature is unknown, for example because firmware introspection cannot report parameters.
- a **real API**: it accepts anything, for example a frozen wrapper that forwards its arguments.

Discarding a real API rejects valid calls, while keeping a placeholder can hide a better signature.
`@mp_available` marks a signature as intentional, which separates the two:

| Frozen stub | Merged stub | Result |
| --- | --- | --- |
| `log(*args, **kwargs)` | `log(msg: str)` | frozen kept |
| `log(*args, **kwargs)` | `@mp_available log(msg: str)` | parameters replaced |
| `@mp_available log(*args, **kwargs)` | any signature | frozen parameters kept |
| `f(a, b=1)` | `f(*args, **kwargs)` | frozen parameters kept |
| class with a base, no `fill` | `fill(self, *args, **kwargs)` | not added, it would hide the inherited `fill` |
| class with a base, no `fill` | `@mp_available fill(self, *args, **kwargs)` | added |
| no `bitstream` | `bitstream(*args, **kwargs)` | added, there is nothing to hide |

An untyped variadic `__init__` is likewise only added when it is marked `@mp_available`.
Variadics with concrete annotations, such as `*items: bytes`, are never treated as placeholders.
An unmarked frozen placeholder therefore stays vague, which is safer than rejecting valid calls.
To replace it, decorate the documented (reference) signature with `@mp_available`.

### Socket stub packaging

When packaging a port's socket stub under `stdlib/`, the publisher removes the
legacy `from stdlib.socket import *` import. The shared MicroPython stdlib no
longer ships a base socket stub, and the import would point back to the port's
own stub after relocation. The enriched MicroPython declarations are preserved.

### U-module aliases

U-module aliases explicitly re-export the public names of their canonical stubs.
When a canonical stub is absent from the target and optional source folders,
the generator checks `micropython-stdlib-stubs/stdlib` under the configured
publish root. The alias header identifies a shared stdlib target, and the
missing-stub warning is only emitted if that lookup also fails.
Declare imported public names using explicit re-exports, such as
`from .core import run as run`. Documentation and merged-stub generation refresh
aliases after enrichment, so the aliases include newly added canonical exports.
Merged output is import-sorted and formatted after alias regeneration, so packages
retain consistent import ordering even when canonical declaration order changes.

(inherited-method-pruning)=
### Inherited method placeholders

During folder enrichment, the merge pipeline builds a module-qualified inheritance index from the matching doc-stub files. This supports parent and child classes in the same file or in separate files, including imported, aliased, and qualified base names.

When a firmware child class contains a generated `*args, **kwargs` method with a weak return type such as `Any` or `Incomplete`, the merger removes that method if an unambiguous ancestor provides a richer, arity-compatible contract. Static type checkers then use normal inheritance to expose the ancestor's parameter and return types instead of the generic child placeholder. This behavior is generic and is not limited to particular classes or method names.

The merger preserves the child declaration when it cannot prove that removal is safe. In particular, it does not remove:

- `__init__` or `__new__` methods
- methods with meaningful child parameters, return types, docstrings, or decorators
- methods documented directly on the child
- methods whose recorded firmware arity conflicts with the ancestor contract
- methods with unresolved parents or ambiguous multiple inheritance

The merger does not copy ancestor signatures into the child. It only removes proven generated shadows so ordinary Python inheritance provides the documented contract.

To run a codemos use the `codemod` command:

``` bash
python -m libcst.tool codemod <codemod.name> arguments ...

```
examples: 
 * `python -m libcst.tool codemod add_comment.AddComment --help`  
   Get help on the add_comment codemod

## add_comment.AddComment codemod

`Addcomment`  is used to add comments to frozen modudels and modules that are copied from other sources in order to clarify their origin.

examples: 
 * `python -m libcst.tool codemod add_comment.AddComment --help`  
   Get help on the add_comment codemod
  
  * `python -m libcst.tool codemod add_comment.AddComment --comment="This is a comment" ./module.py`  
    Add a comment to the module.py file.  
    `--comment` can be specified multple times to add more comment lines.  
    The comment will be added below any existing comments at the top of the file, and will be prefixed with "# " if it is not already present.  
    If the first comment line already exists in the source code, no comments will be added

  * `python -m libcst.tool codemod add_comment.AddComment --include-stubs  --comment="MicroPython 1.18 frozen modules" ./stubs/micropython-v1_18-frozen`  
    Add a comment to all the .py and .pyi files in the frozen module folder.

## How to run a codemode from the commandline


merge_docstub.MergeCommand 

examples: 
 * `python -m libcst.tool codemod merge_docstub.MergeCommand --help`  
   Get help on the add_comment codemod


## Where are codemods used 
- To merge the type-rich information from a doc-stub into a firmware stub

- To create the different variants of `createstubs.py` 
  `stubber make-variants` 
  This will use moding the code to: 
  - a memory efficient version (low memory)
  - a version that allows the MCU to restart without losing the progress ( very low memory)

[libcts]: https://libcst.readthedocs.io/en/latest/index.html

