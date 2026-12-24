"""The periodic display checks do next to nothing while the model is unchanged.

They run twice a second whatever is open. Work that scales with the model, such
as walking scene graphs or listing edges, once kept the window busy all the time
with a few dozen parts. These count that work rather than time it.
"""
from collections import Counter
import os
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import FreeCAD as App
import Part
from pivy import coin

from simplecad.core import geometry
from simplecad.document import appearance, visibility
from simplecad.gui import command_state, display, polling, snapping, viewport_style as vs

V = App.Vector


def view_provider(edges=0):
    """A stand-in with a native face material and an edge set of straight edges."""
    root, material, lines = coin.SoSeparator(), coin.SoMaterial(), coin.SoIndexedLineSet()
    root.ref()
    material.setName('ShapeMaterial')
    indices = [i for edge in range(edges) for i in (2 * edge, 2 * edge + 1, -1)]
    lines.coordIndex.setValues(0, len(indices), indices)
    root.addChild(material)
    root.addChild(lines)
    return NS(RootNode=root, Visibility=True, ShapeAppearance=[App.Material()], update=lambda: None), material, lines


def feature(name, shape, view):
    return NS(Name=name, Label=name, TypeId='Part::Feature', Shape=shape, ViewObject=view, Document=NS(Name='Poll'),
              isDerivedFrom=lambda kind: kind == 'Part::Feature')


class RotationTests(unittest.TestCase):
    def test_a_small_document_is_always_checked_whole(self):
        rotation, items = polling.Rotation(), list(range(polling.SHARE))
        self.assertEqual([rotation.take(items) for _ in range(3)], [items] * 3)

    def test_a_large_one_is_covered_in_equal_shares(self):
        rotation, items = polling.Rotation(), list(range(4 * polling.SHARE - 3))
        shares = [rotation.take(items) for _ in range(4)]
        self.assertLessEqual(max(map(len, shares)), polling.SHARE)
        self.assertEqual(sorted(sum(shares, [])), items)
        self.assertEqual(rotation.take(items), shares[0])
        self.assertEqual(rotation.take(items[:30]), items[25:30])  # Objects were deleted.
        self.assertEqual(rotation.take(items[:30]), items[:25])


class MaterialRevisionTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(appearance.forget, 'Poll')

    def test_it_changes_only_when_the_material_is_written(self):
        view, material, _ = view_provider()
        obj, held = feature('Part', None, view), material.getRefCount()
        first = appearance.revision(obj)
        self.assertEqual(material.getRefCount(), held + 1)
        self.assertEqual({appearance.revision(obj) for _ in range(20)}, {first})
        material.transparency.setValue(.5)  # No event loop turn in between.
        second = appearance.revision(obj)
        self.assertNotEqual(second, first)
        obj.ViewObject = view_provider()[0]  # Undo can give an object a new view provider.
        self.assertNotIn(appearance.revision(obj), (first, second))
        self.assertEqual(material.getRefCount(), held)  # The old one is let go of.

    def test_an_ambiguous_material_is_read_every_time(self):
        view, _, _ = view_provider()
        other = coin.SoMaterial()
        other.setName('ShapeMaterial')
        view.RootNode.addChild(other)
        self.assertIsNone(appearance.revision(feature('Body', None, view)))
        self.assertIsNone(appearance.revision(NS(isDerivedFrom=lambda kind: False)))

    def test_a_deleted_object_is_let_go_of(self):
        view, material, _ = view_provider()
        held = material.getRefCount()
        appearance.revision(feature('Part', None, view))
        self.assertEqual(material.getRefCount(), held + 1)
        with patch.object(appearance.App, 'listDocuments', return_value={'Poll': NS(getObject=lambda name: None)}):
            appearance.forget()
        self.assertEqual(material.getRefCount(), held)


class EdgeMaskTests(unittest.TestCase):
    def test_masked_again_only_after_freecad_rewrites_the_edges(self):
        _, _, lines = view_provider(3)
        native, changes = tuple(lines.coordIndex.getValues()), []
        mask = display.EdgeMask(lines, lambda: changes.append(1))
        self.addCleanup(mask.close)
        with patch.object(display, 'mask_indices', wraps=display.mask_indices) as masked:
            for _ in range(20):
                mask.apply({1}, 3)
            self.assertEqual((masked.call_count, changes), (1, []))
            hidden = tuple(lines.coordIndex.getValues())
            self.assertEqual(hidden, (0, 1, -1, 2, 2, -1, 4, 5, -1))
            mask.apply({0}, 3)
            self.assertEqual(tuple(lines.coordIndex.getValues()), (0, 0, -1, 2, 3, -1, 4, 5, -1))
            lines.coordIndex.setValues(0, len(native), list(native))
            self.assertTrue(changes)  # Reported at once, before the next frame.
            mask.apply({0}, 3)
            self.assertEqual(tuple(lines.coordIndex.getValues()), (0, 0, -1, 2, 3, -1, 4, 5, -1))


class SeamDisplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from simplecad.gui.qt import QtWidgets
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        shape = Part.makeCylinder(2, 5)
        self.view, self.material, self.lines = view_provider(len(shape.Edges))
        self.obj = feature('Pin', shape, self.view)
        self.seams = display.SeamDisplay()
        self.seams.running = True
        self.addCleanup(appearance.forget, 'Poll')
        self.addCleanup(self.seams.restore)
        gui = NS(Selection=NS(getSelectionEx=lambda *args: [], getPreselection=lambda: None))
        documents = {'Poll': NS(Name='Poll', Objects=[self.obj], getObject=lambda name: self.obj)}
        for target, name, value in ((display, 'Gui', gui), (display.surface_display, 'Gui', gui),
                                    (App, 'listDocuments', lambda: documents), (App, 'GuiUp', True),
                                    # The stand-in's edges are a plain Coin line set.
                                    (display, 'edge_nodes', lambda root: [self.lines])):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def masked(self):
        values = tuple(self.lines.coordIndex.getValues())
        return {i for i in range(len(values) // 3) if values[3 * i] == values[3 * i + 1]}

    def test_unchanged_objects_are_not_synced(self):
        self.seams.refresh()
        self.assertEqual(self.masked(), geometry.seam_indices(self.obj.Shape))
        with patch.object(display.SeamDisplay, 'sync', side_effect=AssertionError('Synced an unchanged object')):
            for _ in range(20):
                self.seams.poll()
                self.seams.refresh()

    def test_each_change_syncs_the_object_once(self):
        self.seams.refresh()
        native = [i for edge in range(3) for i in (2 * edge, 2 * edge + 1, -1)]

        def reshape():
            self.obj.Shape = Part.makeCylinder(3, 5)

        def move():
            self.obj.Shape = self.obj.Shape.copy(False)
            self.obj.Shape.Placement = App.Placement(V(1, 2, 3), App.Rotation())
        for change in (reshape, move, lambda: self.material.diffuseColor.setValue(1, 0, 0),
                       lambda: setattr(self.view, visibility.PROPERTY, '{}'),
                       lambda: self.lines.coordIndex.setValues(0, len(native), native)):
            change()
            with patch.object(self.seams, 'sync', wraps=self.seams.sync) as synced:
                for _ in range(5):
                    self.seams.poll()
            self.assertEqual(synced.call_count, 1)
            self.assertEqual(self.masked(), geometry.seam_indices(self.obj.Shape))

    def test_a_failed_sync_is_tried_again(self):
        with patch.object(self.seams, 'sync', side_effect=ValueError('Face display is still updating.')):
            with self.assertRaises(ValueError):
                self.seams.refresh()
        self.seams.poll()
        self.assertEqual(self.masked(), geometry.seam_indices(self.obj.Shape))

    def test_a_moved_shape_keeps_its_seams(self):
        doc = App.newDocument('Moved')
        self.addCleanup(App.closeDocument, doc.Name)
        pin = doc.addObject('Part::Feature', 'Pin')
        pin.Shape = Part.makeCylinder(2, 5)
        self.obj.Shape = pin.Shape
        self.seams.refresh()
        seams = self.masked()
        pin.Placement = App.Placement(V(5, 0, 0), App.Rotation(V(0, 0, 1), 30))
        self.assertFalse(pin.Shape.isSame(self.obj.Shape))
        self.obj.Shape = pin.Shape
        with patch.object(geometry, 'seam_indices', side_effect=AssertionError('Listed the edges again')):
            self.seams.poll()
        self.assertEqual(self.masked(), seams)


class HiddenFaceTests(unittest.TestCase):
    def test_a_moved_shape_keeps_its_hidden_faces(self):
        doc = App.newDocument('Moved')
        self.addCleanup(App.closeDocument, doc.Name)
        self.addCleanup(visibility.forget_document, doc.Name)
        box = doc.addObject('Part::Feature', 'Box')
        box.Shape = Part.makeBox(1, 2, 3)
        view = NS(PropertiesList=[visibility.PROPERTY], setEditorMode=lambda *args: None)
        obj = NS(Document=doc, Name='Box', Shape=box.Shape, ViewObject=view)
        visibility.set_hidden(obj, {2, 3})
        with patch.object(App, 'GuiUp', True):
            self.assertEqual(visibility.hidden_faces(obj), {2, 3})
            box.Placement = App.Placement(V(5, 0, 0), App.Rotation(V(0, 0, 1), 30))
            obj.Shape = box.Shape
            with patch.object(visibility, 'signature', side_effect=AssertionError('Sampled the shape again')):
                self.assertEqual(visibility.hidden_faces(obj), {2, 3})
            obj.Shape = Part.makeBox(1, 2, 4)
            self.assertEqual(visibility.hidden_faces(obj), set())


class StyleTests(unittest.TestCase):
    def test_a_held_float_is_not_written_again(self):
        # Writing it, even unchanged, redraws the whole view.
        environment, writes = coin.SoEnvironment(), []
        environment.ref()
        record = NS(native=[])
        vs.ViewRecord.hold(record, environment, 'ambientIntensity', .4)
        self.assertAlmostEqual(environment.ambientIntensity.getValue(), .4, places=6)
        sensor = coin.SoNodeSensor(lambda *unused: writes.append(1), None)
        sensor.setPriority(0)
        sensor.attach(environment)
        for _ in range(20):
            vs.ViewRecord.hold(record, environment, 'ambientIntensity', .4)
        self.assertEqual(writes, [])
        environment.ambientIntensity = .2  # FreeCAD applies its own again.
        vs.ViewRecord.hold(record, environment, 'ambientIntensity', .4)
        self.assertAlmostEqual(environment.ambientIntensity.getValue(), .4, places=6)
        sensor.detach()

    def test_line_colours_are_read_again_only_after_a_change(self):
        material = coin.SoMaterial()
        material.ref()
        material.diffuseColor.setValue(.1, .1, .1)
        recolour = vs.Recolour(material, lambda: None)
        self.addCleanup(recolour.detach)
        native, ours = (.1, .1, .1), (0., 0., 1.)
        with patch.object(vs, 'colour_of', wraps=vs.colour_of) as read:
            for _ in range(20):
                recolour.apply(native, ours)
            self.assertEqual(read.call_count, 1)
            self.assertTrue(vs.close(vs.colour_of(material.diffuseColor), ours))
            material.diffuseColor.setValue(.1, .1, .1)
            recolour.apply(native, ours)
            self.assertTrue(vs.close(vs.colour_of(material.diffuseColor), ours))


class FaceRowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from simplecad.gui.qt import QtWidgets
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        from simplecad.gui import face_browser
        from simplecad.gui.qt import QtWidgets
        self.module = face_browser
        self.browser = browser = face_browser.FaceBrowser(None)
        browser.tree = QtWidgets.QTreeWidget()
        browser.running = True
        self.addCleanup(browser.tree.deleteLater)
        self.addCleanup(appearance.forget, 'Poll')
        self.objects = [self.part('Part%d' % i) for i in range(3)]
        doc = NS(Name='Poll', Label='Poll', Objects=self.objects,
                 getObject=lambda name: next((obj for obj in self.objects if obj.Name == name), None))
        gui = NS(Selection=NS(getSelectionEx=lambda *args: [], getPreselection=lambda: None))
        for target, name, value in ((face_browser, 'Gui', gui), (App, 'ActiveDocument', doc), (App, 'GuiUp', True)):
            patcher = patch.object(target, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def part(name):
        from simplecad.gui.qt import QtGui
        view = view_provider()[0]
        view.Icon = QtGui.QIcon()
        return feature(name, Part.makeBox(1, 1, 1), view)

    def restyled(self, *calls):
        with patch.object(self.browser, 'update_eyes', wraps=self.browser.update_eyes) as styled:
            for call in calls:
                call()
            return [args[0][0].Name for args in styled.call_args_list]

    def test_unchanged_rows_are_left_alone(self):
        browser = self.browser
        self.assertEqual(self.restyled(browser.update), ['Part0', 'Part1', 'Part2'])
        self.assertEqual(self.restyled(*[browser.update, browser.refresh] * 10), [])
        self.objects[1].ViewObject.Visibility = False
        self.assertEqual(self.restyled(browser.update, browser.update), ['Part1'])
        browser.slotChangedObject(self.objects[2], 'Shape2')  # Could change its icon.
        self.assertEqual(self.restyled(browser.update, browser.update), ['Part2'])
        browser.slotChangedObject(self.objects[2], 'Tip')
        self.assertEqual(self.restyled(browser.update, browser.update), ['Part0', 'Part1', 'Part2'])

    def test_rows_follow_added_and_removed_objects(self):
        self.browser.update()
        added = self.part('Added')
        self.objects.append(added)
        self.browser.slotCreatedObject(added)
        self.assertEqual(self.restyled(self.browser.update), ['Added'])
        self.objects.remove(added)
        self.browser.slotDeletedObject(added)
        self.browser.update()
        self.assertNotIn('Added', self.browser.records)
        self.assertEqual(self.browser.root.childCount(), 3)
        self.objects[0].Shape = Part.Shape()  # An emptied object has no row.
        self.browser.update()
        self.assertNotIn('Part0', self.browser.records)

    def test_many_rows_are_styled_over_several_turns(self):
        browser, obj = self.browser, self.objects[0]
        role = self.module.QtCore.Qt.AccessibleTextRole
        browser.update()
        with patch.object(self.module, 'ROWS', 2):
            browser.populate(obj.Name)
            item = browser.records[obj.Name]['item']
            texts = lambda: [item.child(i).data(1, role) for i in range(item.childCount())]
            self.assertEqual(texts(), ['Face visible'] * 2 + [None] * 4)
            browser.update()
            self.assertEqual(texts(), ['Face visible'] * 4 + [None] * 2)
            # Changed and changed back halfway: no row may keep the middle state.
            obj.ViewObject.Visibility = False
            browser.update()
            self.assertEqual(texts()[:2], ['Face hidden'] * 2)
            obj.ViewObject.Visibility = True
            for _ in range(4):
                browser.update()
            self.assertEqual(texts(), ['Face visible'] * 6)
            self.assertEqual(self.restyled(browser.update), [])


class SnapSliceTests(unittest.TestCase):
    def test_a_slice_never_measures_more_than_a_few_faces(self):
        from test_dense_deletion import dense_box
        self.addCleanup(snapping._objects.clear)
        shape = dense_box(8)
        obj = NS(Name='Dense', TypeId='Part::Feature', Shape=shape, InList=[], ViewObject=NS(Visibility=True))
        counts = Counter()

        def counted(name):
            original = getattr(snapping.ObjectSnaps, name)

            def measure(*args):
                counts['now'] += 1
                counts[name] += 1
                return original(*args)
            return patch.object(snapping.ObjectSnaps, name, side_effect=measure)
        largest = 0
        with counted('face'), counted('edge'):
            for _ in snapping.warm(NS(Name='Snaps', Objects=[obj]), snapping.snap_options(snapping.preferences.Settings())):
                largest = max(largest, counts.pop('now', 0))
        self.assertEqual((counts['face'], counts['edge']), (len(shape.Faces), len(shape.Edges)))
        self.assertLessEqual(largest, 32)  # A curved one takes most of a millisecond.


class AvailabilityTests(unittest.TestCase):
    def test_a_changed_selection_is_seen_at_once(self):
        answers = iter(['nothing selected', 'a face selected'])
        with patch.object(command_state, 'capture', side_effect=lambda: next(answers)), \
             patch.object(command_state, '_cached', None), patch.object(command_state, '_expires', 0):
            self.assertEqual(command_state.current(), 'nothing selected')
            self.assertEqual(command_state.current(), 'nothing selected')
            command_state.expire()
            self.assertEqual(command_state.current(), 'a face selected')


if __name__ == '__main__':
    unittest.main()
