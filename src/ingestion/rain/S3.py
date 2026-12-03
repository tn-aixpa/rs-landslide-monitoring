from pathlib import Path, PurePosixPath
import posixpath
from s3fs import S3FileSystem

# class S3(str):
#     """
#     A wrapper to overload the / operator, makes it interchangeable with pathlib's path (for the most part)

#     Args:
#         str (_type_): _description_
#     """
#     def __truediv__(self, other): 
#         return S3(posixpath.join(self, other))



class S3Path(PurePosixPath):
    """
    Path but preserves S3 scheme

    Args:
        PurePosixPath (_type_): _description_
    """
    def __str__(self):
        return super().__str__().replace("s3:/", "s3://", 1)

    def glob(self, a) -> list[str]:
        fs = S3FileSystem() # Concrete 
        return fs.glob(a)


