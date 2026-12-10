# -*- coding: utf-8 -*-
"""表の書き出し（CSV・GPKG）。

  * CSV：表に見えている列を、表の並び・表示どおりの文字で書く
  * GPKG：全部の列（元の型）と形のまま書く。前回のファイルを覚えておき、
    そこへレイヤーを足していける。書いたレイヤーはプロジェクトに入れる

書き出す行（絞り込んだ行／選んだ行）はパネルの側で決めて渡す。
全件（14万行）では10秒以上かかるので、進み具合と中止を出す（Progress）。
"""
import csv
import hashlib
import os
import shutil
import tempfile

from qgis.PyQt.QtCore import QCoreApplication, QElapsedTimer, QSettings, Qt
from qgis.PyQt.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)
from qgis.core import (
    QgsCoordinateTransform,
    QgsFeature,
    QgsFeedback,
    QgsFeatureRequest,
    QgsField,
    QgsFields,
    QgsGeometry,
    QgsProject,
    QgsProviderRegistry,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsWkbTypes,
)

_KEY_GPKG = 'compartment_compass/export_gpkg_path'
_KEY_CSV_DIR = 'compartment_compass/export_csv_dir'
_CONTEXT = 'TableExport'

# 書き出し方
MODE_NEW, MODE_APPEND, MODE_OVERWRITE = 'new', 'append', 'overwrite'


def tr(text):
    return QCoreApplication.translate(_CONTEXT, text)


def _busy_hint():
    # Windows では、ほかのソフトが開いているファイルに書けないことが多い
    return tr('Check that the file is not open in another program '
              '(another QGIS, Excel, etc.) and is not being synced '
              '(Nextcloud, OneDrive, etc.).')


def _default_dir():
    return QgsProject.instance().homePath() or os.path.expanduser('~')


# ----------------------------------------------------------------------
# 進み具合と中止
# ----------------------------------------------------------------------

class Canceled(Exception):
    """中止が押された。"""


class Progress:
    """進み具合のバーと「中止」。少し待っても終わらないときだけ出る。

    処理を段階（phase）に分け、段階ごとにバーの受け持ち（start〜end）を決める。
    tick() は0.1秒おきにだけ画面を動かし、中止が押されていれば Canceled を出す。
    途中で止めると書き出し先が壊れる段階は cancelable=False にし、中止を外す。
    """

    def __init__(self, parent, title):
        dlg = QProgressDialog(parent)
        dlg.setWindowTitle(title)
        dlg.setWindowModality(Qt.WindowModality.ApplicationModal)
        dlg.setCancelButtonText(tr('Cancel'))
        dlg.setRange(0, 1000)
        dlg.setMinimumWidth(320)  # 段階の名前が変わっても幅が揺れないように
        dlg.setMinimumDuration(300)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.setValue(0)
        self._dlg = dlg
        self._timer = QElapsedTimer()
        self._timer.start()
        self._start, self._end, self._total = 0, 1000, 1
        self._cancelable = True

    def phase(self, label, total, start, end, cancelable=True):
        self._dlg.setLabelText(label)
        self._start, self._end = int(start * 1000), int(end * 1000)
        self._total = max(int(total), 1)
        if self._cancelable and not cancelable:
            self._dlg.setCancelButton(None)
        self._cancelable = cancelable
        self._update(0)

    def tick(self, done):
        if self._timer.elapsed() < 100:
            return
        self._timer.restart()
        self._update(done)

    def _update(self, done):
        span = self._end - self._start
        self._dlg.setValue(
            self._start + span * min(int(done), self._total) // self._total)
        QApplication.processEvents()
        if self._cancelable and self._dlg.wasCanceled():
            raise Canceled()

    def close(self):
        self._dlg.close()
        self._dlg.deleteLater()


# ----------------------------------------------------------------------
# CSV
# ----------------------------------------------------------------------

def ask_csv_path(parent, base_name):
    """CSV の保存先。やめたら None。"""
    folder = QSettings().value(_KEY_CSV_DIR, '') or _default_dir()
    path, _ = QFileDialog.getSaveFileName(
        parent, tr('Export CSV'), os.path.join(folder, f'{base_name}.csv'),
        'CSV (*.csv)')
    if not path:
        return None
    if not path.lower().endswith('.csv'):
        path += '.csv'
    return path


def write_csv(parent, path, headers, rows, progress):
    """見出しと行（文字の並びを返すもの）を CSV に書く。書いた行数。
    書けなかったら None（知らせは出す）。中止なら Canceled をそのまま出す。
    いったん隣の一時ファイルに書き、書き終えてから置き換える（中止や失敗で、
    前からあったファイルを途中までの中身にしないため）。"""
    part = path + '.part'
    count = 0
    try:
        # Excel で文字化けしないよう BOM 付き UTF-8 にする
        with open(part, 'w', encoding='utf-8-sig', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(headers)
            for row in rows:
                writer.writerow(row)
                count += 1
                progress.tick(count)
        os.replace(part, path)
    except OSError as e:
        _remove_quietly(part)
        QMessageBox.warning(
            parent, tr('Export CSV'),
            tr('Could not write the file.') + ' ' + _busy_hint() + f'\n\n{e}')
        return None
    except BaseException:
        _remove_quietly(part)
        raise
    QSettings().setValue(_KEY_CSV_DIR, os.path.dirname(path))
    return count


def _remove_quietly(path):
    try:
        os.remove(path)
    except OSError:
        pass


# ----------------------------------------------------------------------
# GPKG：書き出し先
# ----------------------------------------------------------------------

def gpkg_layer_names(path):
    """GPKG の中のレイヤー名。ファイルが無ければ空。
    ファイルはあるのにレイヤーが1つも読めないときは None（呼び出し側で止める。
    中が分からないまま書くと、同じ名前のレイヤーを聞かずに置き換えるおそれがある）。"""
    if not path or not os.path.exists(path):
        return []
    md = QgsProviderRegistry.instance().providerMetadata('ogr')
    if md is None:
        return None
    names = [s.name() for s in md.querySublayers(path)]
    return names or None


def _split_source(source):
    """'path|layername=name' → (正規化したパス, レイヤー名)。"""
    parts = source.split('|')
    name = next((p[len('layername='):] for p in parts[1:]
                 if p.startswith('layername=')), '')
    return os.path.normcase(os.path.abspath(parts[0])), name


def _same_target(layer, path, name):
    if not isinstance(layer, QgsVectorLayer) or layer.providerType() != 'ogr':
        return False
    lpath, lname = _split_source(layer.source())
    if lpath != os.path.normcase(os.path.abspath(path)):
        return False
    # レイヤー名の無い GPKG のソースは、1つだけ入っているレイヤーを指す
    return lname == name or (not lname and gpkg_layer_names(path) == [name])


class _GpkgTargetDialog(QDialog):
    """書き出し先の GPKG ファイル・レイヤー名・書き出し方（新規／追加／上書き）。
    レイヤー名の欄では、そのファイルの中のレイヤーを選べる（新しい名前も打てる）。
    既にある名前なら「追加」「上書き」、無い名前なら「新規」になる。"""

    def __init__(self, parent, path, layer_name, mode=MODE_APPEND):
        super().__init__(parent)
        self.setWindowTitle(tr('Export GPKG'))
        v = QVBoxLayout(self)
        form = QFormLayout()
        row = QWidget()
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        self.ed_path = QLineEdit(path)
        self.ed_path.setMinimumWidth(360)
        self.ed_path.editingFinished.connect(self._refresh_names)
        btn = QPushButton(tr('Browse...'))
        btn.clicked.connect(self._browse)
        h.addWidget(self.ed_path, 1)
        h.addWidget(btn)
        form.addRow(tr('File'), row)
        self.cmb_name = QComboBox()
        self.cmb_name.setEditable(True)
        self.cmb_name.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        form.addRow(tr('Layer name'), self.cmb_name)
        modes = QWidget()
        mh = QHBoxLayout(modes)
        mh.setContentsMargins(0, 0, 0, 0)
        self.rb_new = QRadioButton(tr('New'))
        self.rb_append = QRadioButton(tr('Append'))
        self.rb_append.setToolTip(tr(
            'Add the rows to a layer exported from the same table. '
            'Rows that are already there are skipped.'))
        self.rb_over = QRadioButton(tr('Overwrite'))
        self.rb_over.setToolTip(
            tr('Replace the contents of the layer with these rows.'))
        for rb in (self.rb_new, self.rb_append, self.rb_over):
            mh.addWidget(rb)
        mh.addStretch()
        form.addRow(tr('Mode'), modes)
        v.addLayout(form)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        v.addWidget(buttons)
        self._names = []
        self._wanted_mode = mode
        self._refresh_names()
        self.cmb_name.setEditText(layer_name)
        self.cmb_name.currentTextChanged.connect(self._update_modes)
        self._update_modes()

    def _refresh_names(self):
        text = self.cmb_name.currentText()
        # 読めないときは OK のあとで知らせる
        self._names = gpkg_layer_names(self._path()) or []
        self.cmb_name.blockSignals(True)
        self.cmb_name.clear()
        self.cmb_name.addItems(self._names)
        self.cmb_name.setEditText(text)
        self.cmb_name.blockSignals(False)
        self._update_modes()

    def _update_modes(self, *_args):
        exists = self.cmb_name.currentText().strip() in self._names
        self.rb_new.setEnabled(not exists)
        self.rb_append.setEnabled(exists)
        self.rb_over.setEnabled(exists)
        if not exists:
            self.rb_new.setChecked(True)
        elif not (self.rb_append.isChecked() or self.rb_over.isChecked()):
            (self.rb_over if self._wanted_mode == MODE_OVERWRITE
             else self.rb_append).setChecked(True)

    def _path(self):
        path = self.ed_path.text().strip()
        if path and not path.lower().endswith('.gpkg'):
            path += '.gpkg'
        return path

    def _browse(self):
        start = self.ed_path.text().strip() or _default_dir()
        # 既存のファイルにはレイヤーを足すので、上書きの確認は出さない
        path, _ = QFileDialog.getSaveFileName(
            self, tr('GPKG file'), start, 'GeoPackage (*.gpkg)',
            options=QFileDialog.Option.DontConfirmOverwrite)
        if path:
            self.ed_path.setText(path)
            self._refresh_names()

    def values(self):
        mode = (MODE_APPEND if self.rb_append.isChecked()
                else MODE_OVERWRITE if self.rb_over.isChecked() else MODE_NEW)
        return self._path(), self.cmb_name.currentText().strip(), mode


def ask_gpkg_target(parent, default_layer_name, protect=()):
    """書き出し先 (パス, レイヤー名, 書き出し方) を聞く。やめたら None。
    protect のレイヤー（書き出し元）そのものには、追加・上書きさせない。"""
    path = (QSettings().value(_KEY_GPKG, '')
            or os.path.join(_default_dir(), 'compartment_compass_export.gpkg'))
    name, mode = default_layer_name, MODE_APPEND
    title = tr('Export GPKG')
    while True:
        dlg = _GpkgTargetDialog(parent, path, name, mode)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        path, name, mode = dlg.values()
        if not path or not name:
            QMessageBox.information(
                parent, title, tr('Enter a file and a layer name.'))
            continue
        names = gpkg_layer_names(path)
        if names is None:
            QMessageBox.warning(
                parent, title,
                tr('Could not read {0}.').format(os.path.basename(path))
                + ' ' + _busy_hint())
            continue
        exists = name in names
        if mode == MODE_NEW and exists:
            continue  # 画面を出している間に同じ名前ができた。選び直してもらう
        if mode != MODE_NEW and not exists:
            mode = MODE_NEW
        if mode != MODE_NEW and any(
                _same_target(lyr, path, name)
                for lyr in protect if lyr is not None):
            QMessageBox.warning(parent, title, tr(
                '"{0}" is the layer being exported, so it cannot be '
                'appended to or overwritten. Use another name.').format(name))
            continue
        if mode != MODE_NEW and any(
                lyr.isEditable()
                for lyr in QgsProject.instance().mapLayers().values()
                if _same_target(lyr, path, name)):
            QMessageBox.warning(parent, title, tr(
                '"{0}" is being edited in the project. Save or stop editing, '
                'then export again.').format(name))
            continue
        if mode == MODE_OVERWRITE and QMessageBox.question(
                parent, title,
                tr('Replace the contents of "{0}" with these rows?')
                .format(name)
        ) != QMessageBox.StandardButton.Yes:
            continue
        QSettings().setValue(_KEY_GPKG, path)
        return path, name, mode


# ----------------------------------------------------------------------
# GPKG：書き出し
# ----------------------------------------------------------------------

def _export_fields(layer):
    """書き出す列（fid の列は書き出し先が自分で付けるので外す）。(列, 元の列番号)。"""
    src = layer.fields()
    keep = [i for i in range(src.count()) if src.at(i).name().lower() != 'fid']
    fields = QgsFields()
    for i in keep:
        fields.append(QgsField(src.at(i)))
    return fields, keep


def _to_multi(geom):
    """形をマルチの形にした写し（1つのレイヤーに単一・マルチが混ざらないように）。"""
    if geom is None or geom.isNull():
        return QgsGeometry()
    g = QgsGeometry(geom)
    g.convertToMultiType()
    return g


def _source_features(layer, fids, fields, keep):
    """書き出す地物を1つずつ返す（全部をいったんメモリに集めない。
    14万件を集めると約750MB 使った）。"""
    request = QgsFeatureRequest()
    request.setFilterFids(list(fids))
    for f in layer.getFeatures(request):
        nf = QgsFeature(fields)
        attrs = f.attributes()
        nf.setAttributes([attrs[i] for i in keep])
        nf.setGeometry(_to_multi(f.geometry()))
        yield nf


def _row_key(values, geom):
    """同じものかを見分けるかぎ：全部の列の値と形（座標は小数3桁で比べる）。
    たくさん覚えておけるよう、短い要約（ハッシュ）にする。値はまとめて文字に
    する（1つずつ空・NULL をそろえると、14万件×96列で約11秒かかった）。
    書き出し元も書き出し先も同じ書き出しを通った値なので、そろえなくても同じになる。"""
    wkt = geom.asWkt(3) if geom is not None and not geom.isNull() else ''
    text = '\x1f'.join(map(str, values)) + '\x1e' + wkt
    return hashlib.blake2b(text.encode('utf-8'), digest_size=16).digest()


def _write_temp(layer, fids, layer_name, progress,
                crs=None, xf=None, have=None):
    """書き出す地物を一時フォルダの GPKG に書く。(パス, 書いた数, 飛ばした数)。
    だめならその理由の文字。中止なら Canceled（一時フォルダは消す）。
    have：すでにある地物のかぎ（「追加」で飛ばす）。xf：形を写す座標変換。"""
    fields, keep = _export_fields(layer)
    folder = tempfile.mkdtemp(prefix='compartment_compass_')
    path = os.path.join(folder, 'export.gpkg')
    opts = QgsVectorFileWriter.SaveVectorOptions()
    opts.driverName = 'GPKG'
    opts.fileEncoding = 'UTF-8'
    opts.layerName = layer_name
    opts.actionOnExistingFile = (
        QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile)
    writer = QgsVectorFileWriter.create(
        path, fields, QgsWkbTypes.multiType(layer.wkbType()),
        crs if crs is not None else layer.crs(),
        QgsProject.instance().transformContext(), opts)
    written = skipped = done = 0
    error = None
    try:
        if writer.hasError() != QgsVectorFileWriter.WriterError.NoError:
            error = writer.errorMessage() or tr('Export failed.')
        else:
            for feature in _source_features(layer, fids, fields, keep):
                done += 1
                if xf is not None and feature.hasGeometry():
                    geom = QgsGeometry(feature.geometry())
                    geom.transform(xf)
                    feature.setGeometry(geom)
                if have is not None:
                    key = _row_key(feature.attributes(), feature.geometry())
                    if key in have:
                        skipped += 1
                        progress.tick(done)
                        continue
                    have.add(key)  # 書き出す行の中の重なりも1つにする
                if not writer.addFeature(feature):
                    error = writer.errorMessage() or tr('Export failed.')
                    break
                written += 1
                progress.tick(done)
    except BaseException:
        error = True
        raise
    finally:
        del writer  # ファイルを閉じて書き終える
        if error:
            shutil.rmtree(folder, ignore_errors=True)
    if error:
        return error
    return path, written, skipped


def _copy_layer(temp_path, path, layer_name, mode, progress):
    """一時 GPKG のレイヤーを書き出し先へ写す（新規・上書き・追加）。
    だめならその理由の文字。追加は列の名前で合わせて足す（GDAL にまとめて
    足させる。1件ずつ足すより速い：14万件で約27秒→約6秒）。"""
    if mode != MODE_APPEND and not os.path.exists(path):
        # 新しいファイルなら、一時ファイルを移すだけ
        shutil.move(temp_path, path)
        return None
    temp = QgsVectorLayer(
        f'{temp_path}|layername={layer_name}', layer_name, 'ogr')
    opts = QgsVectorFileWriter.SaveVectorOptions()
    opts.driverName = 'GPKG'
    opts.fileEncoding = 'UTF-8'
    opts.layerName = layer_name
    opts.actionOnExistingFile = (
        QgsVectorFileWriter.ActionOnExistingFile.AppendToLayerNoNewFields
        if mode == MODE_APPEND
        else QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer)
    feedback = QgsFeedback()
    feedback.progressChanged.connect(lambda value: progress.tick(value))
    opts.feedback = feedback
    err, msg = QgsVectorFileWriter.writeAsVectorFormatV3(
        temp, path, QgsProject.instance().transformContext(), opts)[:2]
    del temp
    if err != QgsVectorFileWriter.WriterError.NoError:
        return msg or tr('Export failed.')
    return None


def _add_to_project(path, layer_name, mode):
    """書いたレイヤーをプロジェクトに入れる。すでに入っていれば入れ直さずに新しくする。"""
    found = False
    for lyr in QgsProject.instance().mapLayers().values():
        if not _same_target(lyr, path, layer_name):
            continue
        if mode == MODE_APPEND:
            lyr.dataProvider().reloadData()
            lyr.updateExtents()
        else:
            # 上書きは列の構成が変わることがあるので、読み込み元から付け直す
            lyr.setDataSource(lyr.source(), lyr.name(), lyr.providerType())
        lyr.triggerRepaint()
        found = True
    if found:
        return
    lyr = QgsVectorLayer(f'{path}|layername={layer_name}', layer_name, 'ogr')
    if lyr.isValid():
        QgsProject.instance().addMapLayer(lyr)


def write_gpkg(parent, layer, fids, target, progress):
    """target＝(パス, レイヤー名, 書き出し方) に書いて、プロジェクトに入れる。
    (書いた数, 飛ばした数)。だめならその理由を出して None。中止なら Canceled。

    まず一時ファイルに書く（ここまでは中止でき、書き出し先には触れない）。
    そのあと書き出し先へ移す・写す・足す（ここは止めると壊れるので中止を外す）。"""
    path, layer_name, mode = target
    result = None
    if mode == MODE_APPEND:
        result = _prepare_append(layer, fids, path, layer_name, progress)
    else:
        progress.phase(tr('Reading features...'), len(fids), 0.0, 0.8)
        result = _write_temp(layer, fids, layer_name, progress)
    if isinstance(result, str):
        return _gpkg_failed(parent, result)
    temp_path, written, skipped = result
    try:
        progress.phase(tr('Writing to the file...'), 100, 0.8, 1.0,
                       cancelable=False)
        error = None
        if written or mode != MODE_APPEND:  # 追加で足すものが無ければ触らない
            error = _copy_layer(temp_path, path, layer_name, mode, progress)
    finally:
        shutil.rmtree(os.path.dirname(temp_path), ignore_errors=True)
    if error:
        return _gpkg_failed(parent, error)
    _add_to_project(path, layer_name, mode)
    return written, skipped


def _prepare_append(layer, fids, path, layer_name, progress):
    """「追加」の下ごしらえ：書き出し先のかぎを覚え、まだ無い地物だけを一時ファイルへ。
    (一時パス, 書いた数, 飛ばした数)、だめならその理由の文字。"""
    target_layer = QgsVectorLayer(
        f'{path}|layername={layer_name}', layer_name, 'ogr')
    if not target_layer.isValid():
        return tr('Could not open "{0}".').format(layer_name)
    fields, _keep = _export_fields(layer)
    t_names = [f.name() for f in target_layer.fields()
               if f.name().lower() != 'fid']
    s_names = [f.name() for f in fields]
    if set(t_names) != set(s_names):
        return tr('The columns of "{0}" do not match, so the rows cannot be '
                  'appended. Append only to a layer exported from the same '
                  'table.').format(layer_name)
    crs, t_crs = layer.crs(), target_layer.crs()
    xf = (QgsCoordinateTransform(crs, t_crs, QgsProject.instance())
          if crs.isValid() and t_crs.isValid() and crs != t_crs else None)
    progress.phase(tr('Reading the existing layer...'),
                   target_layer.featureCount(), 0.0, 0.3)
    have = set()
    # 書き出し元の列の並びで値を取り出す（名前で1つずつ引くと遅い）
    order = [target_layer.fields().indexOf(n) for n in s_names]
    for i, f in enumerate(target_layer.getFeatures(), 1):
        attrs = f.attributes()
        have.add(_row_key([attrs[j] for j in order], f.geometry()))
        progress.tick(i)
    progress.phase(tr('Reading features...'), len(fids), 0.3, 0.8)
    del target_layer  # 書き出し先のファイルを開いたままにしない
    return _write_temp(layer, fids, layer_name, progress,
                       crs=t_crs if xf is not None else None, xf=xf, have=have)


def _gpkg_failed(parent, error):
    QMessageBox.warning(
        parent, tr('Export GPKG'),
        tr('Could not write the file.') + ' ' + _busy_hint() + f'\n\n{error}')
    return None


def gpkg_done_text(target, written, skipped):
    """書き出したあとに出す知らせの文。"""
    path, layer_name, mode = target
    if mode == MODE_APPEND:
        text = tr('Appended {0} features to "{1}" in {2}.')
    elif mode == MODE_OVERWRITE:
        text = tr('Overwrote "{1}" in {2} with {0} features.')
    else:
        text = tr('Exported {0} features to "{1}" in {2}.')
    text = text.format(f'{written:,}', layer_name, os.path.basename(path))
    if skipped:
        text += ' ' + tr('({0} features already there were skipped.)').format(
            f'{skipped:,}')
    return text
