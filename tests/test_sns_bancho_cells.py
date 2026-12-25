"""番長の価格欄：つながった隣の枠の分割と、商品写真の同系色とつながった帯の切り出し。"""
import importlib.util
import unittest

HAS_CV = importlib.util.find_spec("cv2") is not None and importlib.util.find_spec("numpy") is not None


@unittest.skipUnless(HAS_CV, "OpenCV なし")
class BanchoCellTests(unittest.TestCase):
    def setUp(self):
        from pokemon_box.sns_ocr.stores.bancho import Parser
        self.P = Parser

    def test_merged_red_cell_is_split_by_the_yellow_cells_above(self):
        yellow = [(0, 100, 180, 30), (184, 100, 180, 30), (368, 100, 180, 30)]
        red = [(0, 131, 364, 30), (368, 131, 180, 30)]
        self.assertEqual(self.P._split_by(red, yellow),
                         [(0, 131, 180, 30), (184, 131, 180, 30), (368, 131, 180, 30)])

    def test_separate_cells_and_other_rows_are_kept(self):
        yellow = [(0, 100, 180, 30), (184, 100, 180, 30)]
        red = [(2, 131, 177, 30), (184, 131, 180, 30), (0, 400, 364, 30)]     # 離れた段の帯では分けない
        self.assertEqual(self.P._split_by(red, yellow), red)

    def test_band_joined_to_product_photo_is_trimmed(self):
        import numpy as np
        mask = np.zeros((300, 600), np.uint8)
        mask[200:260, :] = 255            # 価格の帯
        mask[100:200, 100:300] = 255      # 上の商品写真の同系色
        self.assertEqual(self.P._trim_rows(mask, (0, 100, 600, 160)), (0, 200, 600, 60))

    def test_no_band_in_a_photo(self):
        import numpy as np
        mask = np.zeros((300, 600), np.uint8)
        mask[100:200, 100:300] = 255
        self.assertIsNone(self.P._trim_rows(mask, (0, 100, 600, 160)))


if __name__ == "__main__":
    unittest.main()
