from pypdf import PdfReader, PdfWriter
from . utils import qrdecoder
from wand.image import Image
from wand.color import Color
import io
import glob
import os
import multiprocessing as mp
import click
import cv2
import numpy as np
import math
from . utils.colors import *
from tinydb import TinyDB, Query
import copy
import logging
from queue import Empty
import tempfile
import signal

logger = logging.getLogger("omrexams")

class Sort:
    """
    This class is responsible of dispatching the scanned exams from a PDF into
    a set of files, one for each single student, to be further processed later.
    """
    def __init__(self, scanned, sorted, doublecheck, progress_callback=None):
        self.scanned = scanned
        self.sorted = sorted
        self.doublecheck = doublecheck
        self.progress_callback = progress_callback

    def sort(self, resolution=None, paper="AUTO", cancel_check=None):
        if cancel_check:
            cancel_check()
        if not os.path.exists(self.sorted):
            click.secho(f'Creating directory {self.sorted}')
            os.mkdir(self.sorted)
        self.resolution = resolution
        context = mp.get_context("spawn")
        self.tasks_queue = context.JoinableQueue()
        self.results_mutex = context.RLock()
        self.completed_pages = context.Queue()
        self.page_leftovers = context.Queue()
        self.fatal_errors = context.Queue()
        self.fatal_error = context.Event()

        pages = 0
        discarded = []
        tasks = []

        if paper not in ("AUTO", "A4", "A3"):
            raise ValueError(f"Unsupported paper format: {paper}")
        for fn in self.scanned:
            with open(fn, 'rb') as f:
                pdf_file = PdfReader(f)
                for index, page in enumerate(pdf_file.pages):
                    if cancel_check:
                        cancel_check()
                    page_paper = self.detect_paper(page) if paper == "AUTO" else paper
                    if self.progress_callback:
                        self.progress_callback(
                            0, 100, f"{os.path.basename(fn)}: formato {page_paper}, pagina {index + 1}"
                        )
                    halves = (0, 1) if page_paper == "A3" else (None,)
                    for half in halves:
                        tasks.append((fn, index, half))
                        pages += 1
        for task in tasks:
            self.tasks_queue.put(task)

        with click.progressbar(length=pages, label='Dispatching scanned exams',
                               bar_template='%(label)s |%(bar)s| %(info)s',
                               fill_char=click.style(u'█', fg='cyan'),
                               empty_char=' ', show_pos=True) as bar:
            worker_count = min(2, mp.cpu_count())
            for _ in range(worker_count):
                self.tasks_queue.put((None, None, None))
            workers = [
                context.Process(target=self.worker_main) for _ in range(worker_count)
            ]
            prev = 0
            try:
                for worker in workers:
                    worker.start()
                while prev < pages:
                    if self.fatal_error.is_set():
                        raise qrdecoder.A3PaperDetectedError(self.fatal_errors.get(timeout=2))
                    if cancel_check:
                        cancel_check()
                    try:
                        discarded_page = self.completed_pages.get(timeout=0.2)
                    except Empty:
                        if all(worker.exitcode is not None for worker in workers):
                            raise RuntimeError("I processi di smistamento sono terminati prima di completare le pagine.")
                        continue
                    prev += 1
                    if discarded_page is not None:
                        discarded.append(discarded_page)
                    bar.update(1)
                    if self.progress_callback:
                        self.progress_callback(prev, pages, 'Dispatching scanned exams')
                if self.fatal_error.is_set():
                    raise qrdecoder.A3PaperDetectedError(self.fatal_errors.get(timeout=2))
                if cancel_check:
                    cancel_check()
            except BaseException:
                for worker in workers:
                    if worker.pid is not None and worker.is_alive():
                        try:
                            os.killpg(worker.pid, signal.SIGTERM)
                        except ProcessLookupError:
                            worker.terminate()
                for worker in workers:
                    if worker.pid is not None:
                        worker.join(timeout=1)
                        try:
                            os.killpg(worker.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            if worker.is_alive():
                                worker.kill()
                        worker.join(timeout=1)
                for queue in (self.tasks_queue, self.completed_pages, self.page_leftovers, self.fatal_errors):
                    queue.cancel_join_thread()
                    queue.close()
                raise
        with self.results_mutex:
            if not self.page_leftovers.empty():
                click.secho('There are page leftovers, merging them', fg='red', err=True)
                dst_pdf = PdfWriter()
                while not self.page_leftovers.empty():
                    p = PdfReader(io.BytesIO(self.page_leftovers.get()))
                    dst_pdf.append(p)
                with open('leftovers.pdf', 'wb') as f:
                    dst_pdf.write(f)
        click.secho('Finished', fg='red', underline=True)

        for worker in workers:
            worker.join(timeout=1)
        return discarded

    def worker_main(self):
        os.setsid()
        while not self.fatal_error.is_set():
            filename, page, half = self.tasks_queue.get()
            if filename is None or self.fatal_error.is_set():
                break
            discarded_page = None
            try:
                metadata = self.process(filename, page) if half is None else self.process(filename, page, half)
                if metadata is None:
                    discarded_page = {'filename': filename, 'page': page, 'half': half}
                elif self.doublecheck:
                    with TinyDB(self.doublecheck) as db:
                        Exam = Query()
                        table = db.table('exams')
                        result = table.get(Exam.student_id == str(metadata['student_id']))
                        if not result:
                            raise RuntimeError(f"Error double checking: student {metadata['student_id']} is not present in the data file")
                        answers = metadata['correct']
                        if result['answers'] != answers:
                            raise RuntimeError(f"Expected correct answers for student {metadata['student_id']} do not match\ncoded: {answers}/{metadata['correct']}\nexpected: {result[0]['answers']}")
            except qrdecoder.A3PaperDetectedError as e:
                self.fatal_errors.put(str(e))
                self.fatal_error.set()
                return
            except Exception as e:
                print("\n", str(e))
                if "Error processing file" in str(e):
                    discarded_page = {'filename': filename, 'page': page, 'half': half}
            finally:
                self.completed_pages.put(discarded_page)
                self.tasks_queue.task_done()

    def process(self, filename, page, half=None):
        dst_pdf = PdfWriter()
        with open(filename, 'rb') as f:
            current_page = PdfReader(f).pages[page]
            source_media_box = current_page.mediabox
            if half is not None:
                current_page = Sort.split_page(current_page)[half]
            resolution = self.resolution
            if resolution is None:
                media_box = source_media_box
                width_pt = float(media_box.width)
                height_pt = float(media_box.height)

                try:
                    if '/Resources' in current_page and '/XObject' in current_page['/Resources']:
                        xobjects = current_page['/Resources']['/XObject'].get_object()
                        for obj in xobjects:
                            if xobjects[obj]['/Subtype'] == '/Image':
                                width = float(xobjects[obj]['/Width'])
                                height = float(xobjects[obj]['/Height'])
                                dpi_x = width / (width_pt / 72.0)
                                dpi_y = height / (height_pt / 72.0)
                                resolution = round((dpi_x + dpi_y) / 2.0)
                                break
                except Exception:
                    pass

                if resolution is None:
                    try:
                        for embedded_image in current_page.images:
                            if hasattr(embedded_image, 'image') and embedded_image.image:
                                width, height = embedded_image.image.size
                                dpi_x = width / (width_pt / 72.0)
                                dpi_y = height / (height_pt / 72.0)
                                resolution = round((dpi_x + dpi_y) / 2.0)
                                break
                    except Exception:
                        pass

                if resolution is None:
                    resolution = 300

            dst_pdf.add_page(current_page)
            pdf_bytes = io.BytesIO()
            dst_pdf.write(pdf_bytes)
            pdf_bytes.seek(0)
        try:
            image, metadata = self.decode_page(pdf_bytes, resolution, retry=half is not None)
            if metadata is None:
                return None
            if metadata.get('rotated', False):
                image = cv2.rotate(image, cv2.ROTATE_180)
            # perform a rotation and image cropping to the qrcodes
            tl = metadata['top_left_rect'][0]
            br = metadata['bottom_right_rect'][2]
            width, height = br - tl
            rotation = np.array([[1, 0, 0], [0, 1, 0]], dtype=np.float64)
            # FIXME: currently the rotation is not working properly, possibly because the stored precision is not enough
            if False and metadata.get('qrheight') is not None and metadata.get('qrwidth') is not None:
                detected_diag_angle = math.atan(height / width) * 360 / (2 * math.pi)
                expected_diag_angle = math.atan(metadata['qrheight'] / metadata['qrwidth']) * 360 / (2 * math.pi)
                if not np.isclose(detected_diag_angle, expected_diag_angle):
                    logger.debug(f"Correcting rotation by {detected_diag_angle - expected_diag_angle} degrees")
                    rotation = cv2.getRotationMatrix2D(tuple(map(int, tl)),
                        detected_diag_angle - expected_diag_angle, 1.0)
            rows, cols = image.shape[:2]
            image = cv2.warpAffine(image, rotation, (cols, rows), borderValue=WHITE)
            target = os.path.join(self.sorted, f'{metadata["student_id"]}-{metadata["page"]}.png')
            with tempfile.NamedTemporaryFile(dir=self.sorted, prefix=".sort-", suffix=".png", delete=False) as temporary:
                temporary_path = temporary.name
            try:
                if not cv2.imwrite(temporary_path, image):
                    raise OSError("Impossibile salvare la pagina smistata")
                os.replace(temporary_path, target)
            finally:
                if os.path.exists(temporary_path):
                    os.remove(temporary_path)
            return metadata
        except qrdecoder.A3PaperDetectedError as e:
            raise qrdecoder.A3PaperDetectedError(
                f"{os.path.basename(filename)}, pagina {page + 1}: {e}"
            ) from e
        except Exception as e:
            with self.results_mutex:
                self.page_leftovers.put(pdf_bytes.getvalue())
            raise RuntimeError(f"Error processing file {filename}, page {page + 1} \n{str(e)}") from e

    @staticmethod
    def decode_page(pdf_bytes, resolution, *, retry):
        image = Sort.render_page(pdf_bytes, resolution)
        try:
            metadata = qrdecoder.decode(image)
        except qrdecoder.A3PaperDetectedError:
            raise
        except (RuntimeError, cv2.error):
            if not retry or resolution == 200:
                raise
        else:
            if metadata is not None or not retry or resolution == 200:
                return image, metadata
        del image
        logger.debug("Retrying A3 half QR decoding at 200 dpi")
        image = Sort.render_page(pdf_bytes, 200)
        return image, qrdecoder.decode(image)

    @staticmethod
    def render_page(pdf_bytes, resolution):
        pdf_bytes.seek(0)
        with Image(file=pdf_bytes, resolution=resolution) as img:
            img.background_color = Color('white')
            img.alpha_channel = 'remove'
            img_buffer = np.frombuffer(img.make_blob('bmp'), dtype=np.uint8)
            return cv2.imdecode(img_buffer, cv2.IMREAD_GRAYSCALE)

    @staticmethod
    def detect_paper(page):
        dimensions = sorted((
            float(page.cropbox.width) * page.user_unit,
            float(page.cropbox.height) * page.user_unit,
        ))
        for paper, expected in (("A4", (595.28, 841.89)), ("A3", (841.89, 1190.55))):
            if all(math.isclose(actual, nominal, rel_tol=0.08) for actual, nominal in zip(dimensions, expected)):
                return paper
        raise ValueError(
            f"Formato pagina non riconosciuto ({dimensions[0]:.0f} x {dimensions[1]:.0f} pt). "
            "Seleziona A4 o A3 manualmente."
        )

    @staticmethod
    def split_pages(reader):
        writer = PdfWriter()
        for page in reader.pages:
            for half in Sort.split_page(page):
                writer.add_page(half)
        buf = io.BytesIO()
        writer.write(buf)
        buf.seek(0)
        return PdfReader(buf)

    @staticmethod
    def split_page(page):
        p, q = copy.copy(page), copy.copy(page)
        p.mediabox, q.mediabox = copy.copy(p.cropbox), copy.copy(q.cropbox)
        x1, y1 = tuple(map(math.floor, p.mediabox.lower_left))
        x2, y2 = tuple(map(math.floor, p.mediabox.upper_right))
        if x2 - x1 > y2 - y1:
            middle = x1 + math.floor((x2 - x1) / 2)
            q.mediabox.upper_right = (middle, y2)
            q.mediabox.lower_left = (x1, y1)
            p.mediabox.upper_right = (x2, y2)
            p.mediabox.lower_left = (middle, y1)
        else:
            middle = y1 + math.floor((y2 - y1) / 2)
            p.mediabox.upper_right = (x2, y2)
            p.mediabox.lower_left = (x1, middle)
            q.mediabox.upper_right = (x2, middle)
            q.mediabox.lower_left = (x1, y1)
        for half in (q, p):
            half.artbox = half.mediabox
            half.bleedbox = half.mediabox
            half.cropbox = half.mediabox
        return q, p
