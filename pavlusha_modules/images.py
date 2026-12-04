"""Image inspection with visual observations retained in conversation history."""
import base64
import io
from pavlusha_agent.extensions import Contribution, Outcome, Observation
from .services import read_image, validate_view_image_action
from .util import declare, TEXT


class Images:
    name = 'images'
    def __init__(self, root): self.root = root
    def on_event(self, event):
        if event.kind == 'session_started':
            return Contribution(system_instructions='Use view_image to inspect a file; viewed images stay in the current context history until reset.',
                tools=(declare('view_image', 'Inspect a PNG, JPEG or WebP in /work.',
                               {'path': TEXT}, ('path',), self.view),))
    def view(self, args, context):
        validate_view_image_action({'action':'view_image', **args})
        metadata, block = read_image(args['path'], self.root)
        if block is None: return Outcome(metadata)
        url = block['image_url']['url']
        if metadata['format'] == 'WEBP':
            from PIL import Image
            raw = base64.b64decode(url.split(',', 1)[1])
            output = io.BytesIO()
            with Image.open(io.BytesIO(raw)) as image: image.save(output, format='PNG')
            url = 'data:image/png;base64,' + base64.b64encode(output.getvalue()).decode('ascii')
        return Outcome(metadata, observations=(Observation(text='Image: ' + metadata['path'], image=url,
                                                          lifetime='history'),))


def create_extension(*, settings, context):
    if settings: raise ValueError('Images accepts no settings')
    return Images(context['workdir'])
