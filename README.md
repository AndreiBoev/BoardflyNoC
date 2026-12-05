# Boardfly 4×8×32

Минимальный стенд: иерархия TPU 8i (**4 × 8 × 32 = 1024** чипа) в [BookSim 2.0](https://github.com/booksim/booksim2).

![Иерархия Boardfly: K4 на плате, K8 в группе, группы через OCS](images/boardfly-hierarchy.png)

Слева — группа: 8 плат с полносвязными 4 TPU на каждой, платы тоже полносвязны. Справа — pod из групп через OCS.

Порты платы по [официальному deep dive](https://cloud.google.com/blog/products/compute/tpu-8t-and-tpu-8i-technical-deep-dive): **8 copper + 4 OCS**. Медь: K8 + diametric matching 8-го порта через центр группы — пары плат **(0,4)(1,5)(2,6)(3,7)**.

**Компромисс оптики.** Полный K32 даёт только 31 линк/группу при бюджете \(8 \times 4 = 32\), поэтому ровно 4 OCS на каждую плату из одного K32 не собрать. В модели: **K32 + perfect matching** из 16 параллельных OCS (второе ребро между парными группами на другом чипе). Итог: **ровно 4 OCS на плату, 1 на чип**, diam=7, N=1024. Trade-off — у 16 пар групп два оптических пути вместо одного.

```bash
sudo apt-get install -y build-essential flex bison python3
git submodule update --init --recursive
make
```

`scripts/boardfly.py` строит граф (K4 / K8+matching / K32+OCS-matching), проверяет порт-бюджет и диаметр и гоняет четыре профиля BookSim при inj=0.02.

- **random** — `uniform`: назначение равномерно из `0…1023` (BookSim может выбрать тот же узел).
- **bitreverse** — `bitrev`: разворот 10 бит номера чипа (`1024 = 2^10`).
- **tornado** — `tornado({32,2,1})`: номер чипа — две цифры по основанию 32 (чип в группе и номер группы). Каждая сдвигается на `(32+1)/2 − 1 = 15`.
- **hotspot** — `hotspot({{0,32,…,992}})`: весь трафик равномерно на чип 0 платы 0 каждой группы, 32 приёмника с равными весами.

Диаметр **7**: худший путь между чипами разных групп — три hops в группе-источнике, один оптический hop через OCS и три hops в группе назначения.

![Диаметр Boardfly: путь из 7 hops](images/boardfly-diameter.png)

Ожидаемый вывод:

```
n=1024 deg=5-7 mean=6.000 diam=7 asp=5.008 links=3072
random     inj=0.02 latency=25.973 hops=5.982 accepted=0.020
bitreverse inj=0.02 latency=23.539 hops=5.371 accepted=0.020
tornado    inj=0.02 latency=26.341 hops=6.024 accepted=0.020
hotspot    inj=0.02 latency=27.772 hops=6.155 accepted=0.020
```
