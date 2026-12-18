"""
meandra.integration.data
========================

Integration adapters for Morpha data structures.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Type, Union, Callable
import logging

if TYPE_CHECKING:
    # Morpha is an optional dependency, absent from the environment of the type checker.
    # fmt: off
    from morpha.io.savers import Saver  # type: ignore[import-not-found, import-untyped, unused-ignore]
    from morpha.io.loaders import Loader  # type: ignore[import-not-found, import-untyped, unused-ignore]
    # fmt: on
    from meandra.core.node import Node

from meandra.api.decorators import NodeSpec
from meandra.datastore.io_handlers import IOHandler
from meandra.integration.protocols import IOBackendDescriptor
from meandra.utils.typing import check_type

logger = logging.getLogger(__name__)


class DataStructureIOHandler(IOHandler):
    """
    IOHandler that bridges Meandra's I/O system with Morpha's Saver/Loader.

    Provides seamless integration between Meandra workflows and Morpha's
    type-safe data persistence layer.

    Parameters
    ----------
    saver_cls : Optional[Type[Saver]]
        Morpha Saver class for writing. If None, uses auto-detection.
    loader_cls : Optional[Type[Loader]]
        Morpha Loader class for reading. If None, uses auto-detection.

    Examples
    --------
    >>> from morpha.io.savers import SaverPKL
    >>> from morpha.io.loaders import LoaderPKL
    >>> handler = DataStructureIOHandler(SaverPKL, LoaderPKL)
    >>> handler.write("output.pkl", my_data_structure)
    >>> data = handler.read("output.pkl")
    """

    EXTENSIONS: List[str] = [
        ".pkl",
        ".pickle",
        ".npy",
        ".npz",
        ".yaml",
        ".yml",
        ".json",
        ".h5",
        ".hdf5",
    ]

    _EXTENSION_MAP: Dict[str, IOBackendDescriptor] = {
        ".pkl": IOBackendDescriptor(".pkl", "SaverPKL", "LoaderPKL"),
        ".pickle": IOBackendDescriptor(".pickle", "SaverPKL", "LoaderPKL"),
        ".npy": IOBackendDescriptor(".npy", "SaverNPY", "LoaderNPY"),
        ".npz": IOBackendDescriptor(".npz", "SaverNPZ", "LoaderNPZ"),
        ".yaml": IOBackendDescriptor(".yaml", "SaverYAML", "LoaderYAML"),
        ".yml": IOBackendDescriptor(".yml", "SaverYAML", "LoaderYAML"),
        ".json": IOBackendDescriptor(".json", "SaverJSON", "LoaderJSON"),
        ".h5": IOBackendDescriptor(".h5", "SaverHDF5", "LoaderHDF5"),
        ".hdf5": IOBackendDescriptor(".hdf5", "SaverHDF5", "LoaderHDF5"),
    }

    def __init__(
        self,
        saver_cls: Optional[Type["Saver"]] = None,
        loader_cls: Optional[Type["Loader"]] = None,
    ) -> None:
        """Initialize with Morpha Saver and Loader classes."""
        self.saver_cls = saver_cls
        self.loader_cls = loader_cls

    def read(self, path: Union[str, Path]) -> Any:
        """
        Read data using Morpha's Loader.

        Parameters
        ----------
        path : Union[str, Path]
            Path to the file.

        Returns
        -------
        Any
            Loaded data structure.
        """
        path = Path(path)

        if self.loader_cls is not None:
            loader = self.loader_cls(path)
            return loader.load()

        # Auto-detect loader based on extension
        loader_cls = self._get_loader_for_path(path)
        if loader_cls is None:
            raise ValueError(f"No loader found for extension: {path.suffix}")

        loader = loader_cls(path)
        return loader.load()

    def write(self, path: Union[str, Path], data: Any) -> None:
        """
        Write data using Morpha's Saver.

        Parameters
        ----------
        path : Union[str, Path]
            Path to the file.
        data : Any
            Data structure to write.
        """
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)

        if self.saver_cls is not None:
            saver = self.saver_cls(path)
            saver.save(data)
            return

        # Auto-detect saver based on extension
        saver_cls = self._get_saver_for_path(path)
        if saver_cls is None:
            raise ValueError(f"No saver found for extension: {path.suffix}")

        saver = saver_cls(path)
        saver.save(data)

    def _get_loader_for_path(self, path: Path) -> Optional[Type["Loader"]]:
        """Get appropriate Loader class for file extension.

        Parameters
        ----------
        path : Path
            Path to the file.

        Returns
        -------
        Optional[Type[Loader]]
            Loader class for the file extension, or None if unsupported.
        """
        try:
            # Optional dependency, absent from the environment of the type checker.
            # fmt: off
            # pylint: disable-next=import-outside-toplevel
            from morpha.io import loaders as morpha_loaders  # type: ignore[import-not-found, import-untyped, unused-ignore]
            # fmt: on

            ext = path.suffix.lower()
            if ext not in self._EXTENSION_MAP:
                return None
            loader_cls = self._EXTENSION_MAP[ext].resolve_loader(morpha_loaders)
            if loader_cls is None:
                raise ValueError(
                    f"Loader class '{self._EXTENSION_MAP[ext].loader_name}' "
                    f"not found for extension '{ext}'"
                )
            return loader_cls
        except ImportError:
            logger.warning("Morpha loaders not available")
            return None

    def _get_saver_for_path(self, path: Path) -> Optional[Type["Saver"]]:
        """Get appropriate Saver class for file extension.

        Parameters
        ----------
        path : Path
            Path to the file.

        Returns
        -------
        Optional[Type[Saver]]
            Saver class for the file extension, or None if unsupported.
        """
        try:
            # Optional dependency, absent from the environment of the type checker.
            # fmt: off
            # pylint: disable-next=import-outside-toplevel
            from morpha.io import savers as morpha_savers  # type: ignore[import-not-found, import-untyped, unused-ignore]
            # fmt: on

            ext = path.suffix.lower()
            if ext not in self._EXTENSION_MAP:
                return None
            saver_cls = self._EXTENSION_MAP[ext].resolve_saver(morpha_savers)
            if saver_cls is None:
                raise ValueError(
                    f"Saver class '{self._EXTENSION_MAP[ext].saver_name}' "
                    f"not found for extension '{ext}'"
                )
            return saver_cls
        except ImportError:
            logger.warning("Morpha savers not available")
            return None

    @classmethod
    def register_extension(cls, extension: str, saver_name: str, loader_name: str) -> None:
        """Register a custom Saver/Loader by extension.

        Parameters
        ----------
        extension : str
            File extension to register (with or without leading dot).
        saver_name : str
            Name of the Morpha Saver class.
        loader_name : str
            Name of the Morpha Loader class.
        """
        if not extension.startswith("."):
            extension = f".{extension}"
        cls._EXTENSION_MAP[extension.lower()] = IOBackendDescriptor(
            extension.lower(),
            saver_name,
            loader_name,
        )
        if extension.lower() not in cls.EXTENSIONS:
            cls.EXTENSIONS.append(extension.lower())

    @classmethod
    def supports(cls, path: Union[str, Path]) -> bool:
        """Check if this handler supports the given file path.

        Parameters
        ----------
        path : Union[str, Path]
            Path to the file.

        Returns
        -------
        bool
            True if the file extension is supported.
        """
        suffix = Path(path).suffix.lower()
        return suffix in cls.EXTENSIONS


def create_typed_node(
    name: str,
    func: Callable[[Dict[str, Any]], Any],
    input_types: Optional[Dict[str, Type[Any]]] = None,
    output_types: Optional[Dict[str, Type[Any]]] = None,
    allow_missing_inputs: bool = False,
    allow_missing_outputs: bool = False,
    **kwargs: Any,
) -> "Node":
    """
    Create a Node with type validation contracts.

    Creates input and output contracts that validate data types,
    supporting both primitive types and Morpha DataStructure types.

    Parameters
    ----------
    name : str
        Node name.
    func : Callable[[Dict[str, Any]], Any]
        Node function.
    input_types : Optional[Dict[str, Type[Any]]]
        Mapping of input names to expected types.
    output_types : Optional[Dict[str, Type[Any]]]
        Mapping of output names to expected types.
    allow_missing_inputs : bool
        If True, skip validation for missing input keys.
    allow_missing_outputs : bool
        If True, skip validation for missing output keys.
    **kwargs : Any
        Additional arguments passed to Node constructor. ``inputs`` and ``outputs`` default to the
        names of `input_types` and `output_types`.

    Returns
    -------
    Node
        Node with type validation contracts.

    Examples
    --------
    >>> import numpy as np
    >>> def process(inputs):
    ...     return {"result": inputs["data"] * 2}
    >>>
    >>> node = create_typed_node(
    ...     "processor",
    ...     process,
    ...     input_types={"data": np.ndarray},
    ...     output_types={"result": np.ndarray},
    ... )
    """

    def input_contract(inputs: Dict[str, Any]) -> None:
        if input_types is None:
            return
        for key, expected_type in input_types.items():
            if key not in inputs:
                if allow_missing_inputs:
                    continue
                raise KeyError(f"Missing required input '{key}'")
            value = inputs[key]
            if not check_type(value, expected_type):
                raise TypeError(f"Input '{key}' expected {expected_type}, got {type(value)}")

    def output_contract(outputs: Dict[str, Any]) -> None:
        if output_types is None:
            return
        for key, expected_type in output_types.items():
            if key not in outputs:
                if allow_missing_outputs:
                    continue
                raise KeyError(f"Missing required output '{key}'")
            value = outputs[key]
            if not check_type(value, expected_type):
                raise TypeError(f"Output '{key}' expected {expected_type}, got {type(value)}")

    kwargs.setdefault("inputs", list(input_types or []))
    kwargs.setdefault("outputs", list(output_types or []))
    return NodeSpec(
        name=name,
        func=func,
        input_contract=input_contract if input_types else None,
        output_contract=output_contract if output_types else None,
        **kwargs,
    ).to_node()
